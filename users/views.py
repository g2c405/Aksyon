from rest_framework.generics import CreateAPIView, ListAPIView, RetrieveUpdateAPIView, RetrieveAPIView
from rest_framework.views import APIView
from .serializers import RegisterUserSerializer, UserSerializer, PrivilegedAdminMeSerializer, AdminSerializer, AdminUserSerializer, AdminUserUpdateSerializer, AdminMeSerializer, AdminCreateSerializer, AdminUpdateSerializer
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework import status
from django.contrib.auth import get_user_model
User = get_user_model()
from .permissions import IsUser, IsAdmin, IsPrivilegedAdmin
from django.contrib.auth import authenticate
from rest_framework.authtoken.models import Token
from rest_framework.authtoken.views import ObtainAuthToken
from django.contrib.auth.tokens import default_token_generator
from django.shortcuts import render
from .utils import (
    generate_password_reset_token,
    generate_email_change_token,
    generate_contact_number_change_token
)
from django.core import signing
import resend
from django.conf import settings
from django.core.exceptions import ValidationError
from django.contrib.auth.password_validation import validate_password
from .serializers import ChangePasswordSerializer, ChangeEmailSerializer, ChangeContactNumberSerializer
from .serializers import AdminCreateSerializer
from core.choices import Role
from notifications.services import create_notification
# Added for account-change notifications
from django.db import transaction
from notifications.models import Notification
from core.pagination import StandardResultsSetPagination
from django.shortcuts import get_object_or_404
from rest_framework.permissions import AllowAny
from .models import User, EmailVerificationOTP
from .serializers import (
    VerifyEmailOTPSerializer,
    VerifyPasswordResetOTPSerializer,
)
from .otp_services import (
    issue_otp,
    verify_user_otp,
    OTPNotFound,
    OTPExpired,
    OTPInvalid,
    OTPMaxAttempts,
    OTPResendCooldown,
)
from django.utils import timezone
from audit_logs.services import record_activity
from django.db import IntegrityError
from .serializers import ChangeBarangaySerializer

from django.core import signing
from .otp_services import OTP_EXPIRY_MINUTES
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect

def create_account_change_notification(user, event):
    notification_content = {
        "email_changed": {
            "title": "Email Address Changed",
            "message": (
                "Your account email address was successfully changed. "
                "If you didn't make this change, please secure "
                "your account immediately."
            ),
        },
        "contact_changed": {
            "title": "Contact Number Changed",
            "message": (
                "Your account contact number was successfully changed. "
                "If you didn't make this change, please secure "
                "your account immediately."
            ),
        },
        "password_changed": {
            "title": "Password Changed",
            "message": (
                "Your account password was successfully changed. "
                "If you didn't make this change, please secure "
                "your account immediately."
            ),
        },
        "password_reset": {
            "title": "Password Reset Successful",
            "message": (
                "Your password was successfully reset. "
                "If you didn't make this change, please secure "
                "your account immediately."
            ),
        },

        "barangay_changed": {
            "title": "Residential Barangay Changed",
            "message": (
                "Your residential barangay was successfully changed. "
                "You can only change your residential barangay again "
                "after three months. "
                "If you didn't make this change, please secure "
                "your account immediately."
            ),
        },
    }

    content = notification_content[event]

    return create_notification(
        user=user,
        notification_type="user_warning",
        title=content["title"],
        message=content["message"],
    )

import calendar

def add_three_months(value):
    month = value.month + 3
    year = value.year + (month - 1) // 12
    month = (month - 1) % 12 + 1

    day = min(
        value.day,
        calendar.monthrange(year, month)[1]
    )

    return value.replace(
        year=year,
        month=month,
        day=day,
    )


# Create your views here.

class VerifyEmailView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, user_id):
        user = get_object_or_404(User, pk=user_id)

        if user.email_verified:
            return Response(
                {"detail": "Email address is already verified."},
                status=status.HTTP_200_OK,
            )

        serializer = VerifyEmailOTPSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        code = serializer.validated_data["code"]

        try:
            verify_user_otp(
                user=user,
                purpose=EmailVerificationOTP.Purpose.REGISTRATION,
                submitted_code=code,
            )

        except OTPNotFound:
            return Response(
                {"detail": "No active verification code was found."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        except OTPExpired:
            return Response(
                {"detail": "Your verification code has expired."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        except OTPInvalid:
            return Response(
                {"detail": "The verification code is incorrect."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        except OTPMaxAttempts:
            return Response(
                {
                    "detail": (
                        "Maximum verification attempts reached. "
                        "Please request a new code."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.email_verified = True
        user.save(update_fields=["email_verified"])

        return Response(
            {"detail": "Email address successfully verified."},
            status=status.HTTP_200_OK,
        )

class ResendRegistrationOTPView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, user_id):
        user = get_object_or_404(User, pk=user_id)

        if user.email_verified:
            return Response(
                {"detail": "Email address is already verified."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            issue_otp(
                user=user,
                purpose=EmailVerificationOTP.Purpose.REGISTRATION,
                recipient=user.email,
            )

        except OTPResendCooldown as error:
            return Response(
                {
                    "detail": str(error),
                    "retry_after": error.retry_after,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(error.retry_after)},
            )

        return Response(
            {"detail": "A new verification code has been sent."},
            status=status.HTTP_200_OK,
        )

class ResendEmailChangeOTPView(APIView):
    permission_classes = [IsUser | IsPrivilegedAdmin]

    def post(self, request):
        otp = (
            EmailVerificationOTP.objects
            .filter(
                user=request.user,
                purpose=EmailVerificationOTP.Purpose.EMAIL_CHANGE,
                consumed_at__isnull=True,
                expires_at__gt=timezone.now(),
            )
            .order_by("-created_at")
            .first()
        )

        if not otp or not otp.target_value:
            return Response(
                {"detail": "No pending email change was found."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            issue_otp(
                user=request.user,
                purpose=EmailVerificationOTP.Purpose.EMAIL_CHANGE,
                recipient=otp.target_value,
                target_value=otp.target_value,
            )

        except OTPResendCooldown as error:
            return Response(
                {
                    "detail": str(error),
                    "retry_after": error.retry_after,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(error.retry_after)},
            )

        return Response(
            {"detail": "A new verification code has been sent."},
            status=status.HTTP_200_OK,
        )



class LoginView(ObtainAuthToken):
    permission_classes = [permissions.AllowAny]

    def post(self, request, *args, **kwargs):
        username = request.data.get("username")
        password = request.data.get("password")

        user = authenticate(
            username=username,
            password=password,
        )

        if user is None:
            inactive_user = User.objects.filter(
                username=username,
                is_active=False,
            ).first()

            if inactive_user and inactive_user.check_password(password or ""):
                return Response(
                    {
                        "detail": (
                            "Your account has been disabled. "
                            "Please contact your barangay administrator."
                        ),
                        "code": "account_disabled",
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

            return Response(
                {"detail": "Invalid username or password."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        if not user.email_verified:
            return Response(
                {
                    "detail": "Please verify your email before logging in."
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        token, created = Token.objects.get_or_create(user=user)

        return Response({"token": token.key})


class RegisterView(CreateAPIView):
    permission_classes = [permissions.AllowAny]
    serializer_class = RegisterUserSerializer


class LogoutView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        request.user.auth_token.delete()
        return Response(
            {"message": "Logout successful."},
            status=status.HTTP_200_OK
        )


class ForgotPasswordView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        email = request.data.get("email")

        if not email:
            return Response(
                {"detail": "Email is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        generic_response = {
            "message": (
                "If an account with that email exists, "
                "password reset instructions have been sent."
            )
        }

        user = User.objects.filter(
            email__iexact=email.strip()
        ).first()

        if not user:
            return Response(
                generic_response,
                status=status.HTTP_200_OK,
            )

        token = generate_password_reset_token(user)

        reset_url = (
            f"{settings.BACKEND_URL}/api/users/"
            f"reset-password-page/{user.id}/{token}/"
        )

        try:
            issue_otp(
                user,
                purpose=EmailVerificationOTP.Purpose.PASSWORD_RESET,
                recipient=user.email,
                reset_url=reset_url,
            )

        except OTPResendCooldown:
            # Do not reveal whether the email belongs to an account.
            pass

        return Response(
            generic_response,
            status=status.HTTP_200_OK,
        )

class VerifyPasswordResetOTPView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = VerifyPasswordResetOTPSerializer(
            data=request.data
        )
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["email"]
        code = serializer.validated_data["code"]

        user = User.objects.filter(
            email__iexact=email.strip()
        ).first()

        if not user:
            return Response(
                {"detail": "Invalid or expired verification code."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            verify_user_otp(
                user,
                purpose=EmailVerificationOTP.Purpose.PASSWORD_RESET,
                submitted_code=code,
            )

        except (
            OTPNotFound,
            OTPExpired,
            OTPInvalid,
            OTPMaxAttempts,
        ):
            return Response(
                {"detail": "Invalid or expired verification code."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        reset_token = signing.dumps(
            {
                "user_id": user.pk,
                "password_hash": user.password,
            },
            salt="password-reset-otp",
        )

        return Response(
            {
                "message": "Verification successful.",
                "reset_token": reset_token,
            },
            status=status.HTTP_200_OK,
        )

class ChangePasswordView(APIView):
    permission_classes = [IsUser | IsAdmin | IsPrivilegedAdmin]

    def post(self, request):
        serializer = ChangePasswordSerializer(
            data=request.data,
            context={"request": request},
        )

        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            request.user.set_password(
                serializer.validated_data["new_password"]
            )

            request.user.save(
                update_fields=["password"]
            )

            create_account_change_notification(
                request.user,
                "password_changed",
            )

        return Response(
            {
                "detail": "Password changed successfully."
            },
            status=status.HTTP_200_OK,
        )


class ChangeEmailView(APIView):
    permission_classes = [IsUser | IsPrivilegedAdmin]

    def post(self, request):
        serializer = ChangeEmailSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)

        new_email = serializer.validated_data["new_email"]

        try:
            issue_otp(
                user=request.user,
                purpose=EmailVerificationOTP.Purpose.EMAIL_CHANGE,
                recipient=new_email,
                target_value=new_email,
            )

        except OTPResendCooldown as error:
            return Response(
                {
                    "detail": str(error),
                    "retry_after": error.retry_after,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(error.retry_after)},
            )

        return Response(
            {
                "detail": (
                    "A verification code has been sent to your new email address."
                )
            },
            status=status.HTTP_200_OK,
        )

class VerifyEmailChangeView(APIView):
    permission_classes = [IsUser | IsPrivilegedAdmin]

    def post(self, request):
        serializer = VerifyEmailOTPSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        code = serializer.validated_data["code"]

        try:
            otp = verify_user_otp(
                user=request.user,
                purpose=EmailVerificationOTP.Purpose.EMAIL_CHANGE,
                submitted_code=code,
            )

        except OTPNotFound:
            return Response(
                {"detail": "No active verification code was found."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        except OTPExpired:
            return Response(
                {"detail": "Your verification code has expired."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        except OTPInvalid:
            return Response(
                {"detail": "The verification code is incorrect."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        except OTPMaxAttempts:
            return Response(
                {
                    "detail": (
                        "Maximum verification attempts reached. "
                        "Please request a new code."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        new_email = otp.target_value

        if not new_email:
            return Response(
                {"detail": "The verification request is invalid."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if User.objects.filter(email__iexact=new_email).exclude(
            pk=request.user.pk
        ).exists():
            return Response(
                {"detail": "This email address is already in use."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        request.user.email = new_email
        request.user.save(update_fields=["email"])

        create_account_change_notification(
            request.user,
            "email_changed",
        )

        return Response(
            {"detail": "Email address successfully updated."},
            status=status.HTTP_200_OK,
        )

class ChangeContactNumberView(APIView):
    permission_classes = [IsUser | IsPrivilegedAdmin]

    def post(self, request):
        serializer = ChangeContactNumberSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)

        new_contact_number = serializer.validated_data["new_contact_number"]

        if not request.user.email:
            return Response(
                {"detail": "Your account does not have a registered email address."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if User.objects.filter(
            contact_number=new_contact_number
        ).exclude(pk=request.user.pk).exists():
            return Response(
                {"detail": "This contact number is already in use."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            issue_otp(
                user=request.user,
                purpose=EmailVerificationOTP.Purpose.CONTACT_CHANGE,
                recipient=request.user.email,
                target_value=new_contact_number,
            )

        except OTPResendCooldown as error:
            return Response(
                {
                    "detail": str(error),
                    "retry_after": error.retry_after,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(error.retry_after)},
            )

        return Response(
            {
                "detail": (
                    "A verification code has been sent to your registered email address."
                )
            },
            status=status.HTTP_200_OK,
        )

class VerifyContactNumberChangeView(APIView):
    permission_classes = [IsUser | IsPrivilegedAdmin]

    def post(self, request):
        serializer = VerifyEmailOTPSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        code = serializer.validated_data["code"]

        try:
            otp = verify_user_otp(
                user=request.user,
                purpose=EmailVerificationOTP.Purpose.CONTACT_CHANGE,
                submitted_code=code,
            )

        except OTPNotFound:
            return Response(
                {"detail": "No active verification code was found."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        except OTPExpired:
            return Response(
                {"detail": "Your verification code has expired."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        except OTPInvalid:
            return Response(
                {"detail": "The verification code is incorrect."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        except OTPMaxAttempts:
            return Response(
                {
                    "detail": (
                        "Maximum verification attempts reached. "
                        "Please request a new code."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        new_contact_number = otp.target_value

        if not new_contact_number:
            return Response(
                {"detail": "The verification request is invalid."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if User.objects.filter(
            contact_number=new_contact_number
        ).exclude(pk=request.user.pk).exists():
            return Response(
                {"detail": "This contact number is already in use."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        request.user.contact_number = new_contact_number
        try:
            with transaction.atomic():
                request.user.contact_number = new_contact_number
                request.user.save(update_fields=["contact_number"])

        except IntegrityError:
            return Response(
                {"detail": "This contact number is already in use."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            {"detail": "Contact number successfully updated."},
            status=status.HTTP_200_OK,
        )

class ResendContactNumberChangeOTPView(APIView):
    permission_classes = [IsUser | IsPrivilegedAdmin]

    def post(self, request):
        otp = (
            EmailVerificationOTP.objects
            .filter(
                user=request.user,
                purpose=EmailVerificationOTP.Purpose.CONTACT_CHANGE,
            )
            .order_by("-created_at")
            .first()
        )

        if not otp or otp.consumed_at is not None or not otp.target_value:
            return Response(
                {"detail": "No pending contact number change was found."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not request.user.email:
            return Response(
                {"detail": "Your account does not have a registered email address."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            issue_otp(
                user=request.user,
                purpose=EmailVerificationOTP.Purpose.CONTACT_CHANGE,
                recipient=request.user.email,
                target_value=otp.target_value,
            )

        except OTPResendCooldown as error:
            return Response(
                {
                    "detail": str(error),
                    "retry_after": error.retry_after,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(error.retry_after)},
            )

        return Response(
            {"detail": "A new verification code has been sent."},
            status=status.HTTP_200_OK,
        )

class ChangeBarangayView(APIView):
    permission_classes = [IsUser]

    def post(self, request):
        serializer = ChangeBarangaySerializer(
            data=request.data,
            context={"request": request},
        )

        serializer.is_valid(raise_exception=True)

        user = request.user
        now = timezone.now()

        last_changed = user.residential_barangay_changed_at

        if last_changed:
            next_change_allowed = add_three_months(
                last_changed
            )

            if now < next_change_allowed:
                return Response(
                    {
                        "detail": (
                            "You can only change your residential "
                            "barangay once every three months."
                        ),
                        "next_change_allowed": (
                            next_change_allowed.isoformat()
                        ),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        new_barangay = serializer.validated_data[
            "new_residential_barangay"
        ]

        with transaction.atomic():
            user.residential_barangay = new_barangay
            user.residential_barangay_changed_at = now

            user.save(
                update_fields=[
                    "residential_barangay",
                    "residential_barangay_changed_at",
                ]
            )

            create_account_change_notification(
                user,
                "barangay_changed",
            )

        return Response(
            {
                "detail": (
                    "Residential barangay successfully changed."
                ),
                "residential_barangay": user.residential_barangay,
                "next_change_allowed": (
                    add_three_months(now).isoformat()
                ),
            },
            status=status.HTTP_200_OK,
        )



class ResetPasswordView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        reset_token = request.data.get("reset_token")
        user = None

        # OTP-based recovery
        if reset_token:
            try:
                payload = signing.loads(
                    reset_token,
                    salt="password-reset-otp",
                    max_age=OTP_EXPIRY_MINUTES * 60,
                )

                user = User.objects.get(
                    pk=payload["user_id"]
                )

                # Ensure the credential belongs to the user's
                # current password state.
                if user.password != payload["password_hash"]:
                    raise signing.BadSignature(
                        "Password state has changed."
                    )

            except (
                signing.BadSignature,
                User.DoesNotExist,
                KeyError,
            ):
                return Response(
                    {"detail": "Invalid or expired password reset request."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Existing link/API recovery
        else:
            user_id = request.data.get("user_id")
            token = request.data.get("token")

            if not user_id or not token:
                return Response(
                    {"detail": "Required fields are missing."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                user = User.objects.get(pk=user_id)
            except User.DoesNotExist:
                return Response(
                    {"detail": "Invalid password reset request."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if not default_token_generator.check_token(user, token):
                return Response(
                    {
                        "detail": (
                            "This password reset link is invalid "
                            "or has expired."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        new_password = request.data.get("new_password")

        if not new_password:
            return Response(
                {"detail": "New password is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            validate_password(new_password, user)
        except ValidationError as error:
            return Response(
                {"detail": error.messages},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            user.set_password(new_password)
            user.save(update_fields=["password"])

            # Invalidate any remaining password-reset OTPs.
            EmailVerificationOTP.objects.filter(
                user=user,
                purpose=EmailVerificationOTP.Purpose.PASSWORD_RESET,
                consumed_at__isnull=True,
            ).update(consumed_at=timezone.now())

            # Invalidate the existing DRF authentication token.
            Token.objects.filter(user=user).delete()

            create_account_change_notification(
                user,
                "password_reset",
            )

        return Response(
            {
                "message": "Password has been reset successfully."
            },
            status=status.HTTP_200_OK,
        )


@method_decorator(csrf_protect, name="dispatch")
class PasswordResetPageView(APIView):
    permission_classes = [permissions.AllowAny]

    TEMPLATE = "users/password_reset.html"

    def get_session_key(self, user):
        return f"password_reset_verified_{user.pk}"

    def render_page(
        self,
        request,
        *,
        phase="otp",
        message=None,
        invalid_link=False,
        success=False,
        status_code=200,
    ):
        return render(
            request,
            self.TEMPLATE,
            {
                "phase": phase,
                "message": message,
                "invalid_link": invalid_link,
                "success": success,
            },
            status=status_code,
        )

    def get_valid_user(self, user_id, token):
        try:
            user = User.objects.get(pk=user_id)
        except User.DoesNotExist:
            return None

        if not default_token_generator.check_token(user, token):
            return None

        return user

    def get(self, request, user_id, token):
        user = self.get_valid_user(user_id, token)

        if not user:
            return self.render_page(
                request,
                invalid_link=True,
                message=(
                    "This password reset link is invalid or has expired. "
                    "Please request a new one."
                ),
                status_code=400,
            )

        # If OTP verification already succeeded in this session,
        # refreshing the page should retain the password phase.
        verified = (
            request.session.get(self.get_session_key(user)) == token
        )

        return self.render_page(
            request,
            phase="password" if verified else "otp",
        )

    def post(self, request, user_id, token):
        user = self.get_valid_user(user_id, token)

        if not user:
            return self.render_page(
                request,
                invalid_link=True,
                message=(
                    "This password reset link is invalid or has expired. "
                    "Please request a new one."
                ),
                status_code=400,
            )

        action = request.POST.get("action")
        session_key = self.get_session_key(user)

        # PHASE 1: Verify OTP
        if action == "verify_otp":
            code = request.POST.get("code", "").strip()

            if not code:
                return self.render_page(
                    request,
                    phase="otp",
                    message="Please enter your six-digit verification code.",
                    status_code=400,
                )

            try:
                verify_user_otp(
                    user,
                    purpose=EmailVerificationOTP.Purpose.PASSWORD_RESET,
                    submitted_code=code,
                )

            except (
                OTPNotFound,
                OTPExpired,
                OTPInvalid,
                OTPMaxAttempts,
            ):
                return self.render_page(
                    request,
                    phase="otp",
                    message=(
                        "The verification code is invalid or has expired. "
                        "Please check your code or request a new one."
                    ),
                    status_code=400,
                )

            # Keep successful verification in this browser session.
            request.session[session_key] = token
            request.session.set_expiry(OTP_EXPIRY_MINUTES * 60)

            return self.render_page(
                request,
                phase="password",
            )

        # PHASE 2: Set new password
        if action == "reset_password":
            verified_token = request.session.get(session_key)

            if verified_token != token:
                return self.render_page(
                    request,
                    phase="otp",
                    message=(
                        "Please verify your email first. "
                        "Your verification session may have expired."
                    ),
                    status_code=403,
                )

            new_password = request.POST.get("new_password", "")
            confirm_password = request.POST.get(
                "confirm_password", ""
            )

            if not new_password or not confirm_password:
                return self.render_page(
                    request,
                    phase="password",
                    message="Please fill in both password fields.",
                    status_code=400,
                )

            if new_password != confirm_password:
                return self.render_page(
                    request,
                    phase="password",
                    message="The passwords do not match.",
                    status_code=400,
                )

            try:
                validate_password(new_password, user)
            except ValidationError as error:
                return self.render_page(
                    request,
                    phase="password",
                    message=" ".join(error.messages),
                    status_code=400,
                )

            with transaction.atomic():
                user.set_password(new_password)
                user.save(update_fields=["password"])

                # Invalidate any remaining password-reset OTPs.
                EmailVerificationOTP.objects.filter(
                    user=user,
                    purpose=EmailVerificationOTP.Purpose.PASSWORD_RESET,
                    consumed_at__isnull=True,
                ).update(consumed_at=timezone.now())

                # Invalidate existing API authentication tokens.
                Token.objects.filter(user=user).delete()

                create_account_change_notification(
                    user,
                    "password_reset",
                )

            # Prevent this browser session from reusing the reset flow.
            request.session.pop(session_key, None)

            return self.render_page(
                request,
                success=True,
            )

        return self.render_page(
            request,
            phase="otp",
            message="Invalid password reset request. Please try again.",
            status_code=400,
        )

class MeView(RetrieveAPIView):
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        return self.request.user

    def get_serializer_class(self):
        if self.request.user.role == Role.ADMIN:
            return AdminMeSerializer
        elif self.request.user.role == Role.PRIVILEGED_ADMIN:
            return PrivilegedAdminMeSerializer
        return UserSerializer


class AdminUserListView(ListAPIView):
    permission_classes = [IsAdmin]
    serializer_class = AdminUserSerializer
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        return User.objects.filter(
            residential_barangay=self.request.user.assigned_barangay
        ).order_by("-date_joined")



class AdminUserView(RetrieveUpdateAPIView):
    permission_classes = [IsAdmin]

    def get_queryset(self):
        return User.objects.filter(
            residential_barangay=self.request.user.assigned_barangay
        )

    def get_serializer_class(self):
        if self.request.method in ["PUT", "PATCH"]:
            return AdminUserUpdateSerializer

        return AdminUserSerializer

    @transaction.atomic
    def perform_update(self, serializer):
        # Keep your existing implementation here.
        instance = serializer.instance

        old_values = {
            "is_active": instance.is_active,
            "email": instance.email,
            "suspension_reason": instance.suspension_reason,
            "suspension_detail": instance.suspension_detail,
            "suspension_notes": instance.suspension_notes,
        }

        user = serializer.save()

        changes = {}

        # Track account activation status.
        if old_values["is_active"] != user.is_active:
            changes["is_active"] = {
                "from": old_values["is_active"],
                "to": user.is_active,
            }

        # Track email changes.
        if old_values["email"] != user.email:
            changes["email"] = {
                "from": old_values["email"],
                "to": user.email,
            }

        # Track suspension-related changes.
        for field in (
            "suspension_reason",
            "suspension_detail",
            "suspension_notes",
        ):
            old_value = old_values[field]
            new_value = getattr(user, field)

            if old_value != new_value:
                changes[field] = {
                    "from": old_value,
                    "to": new_value,
                }

        # Do not create logs for unchanged submissions.
        if not changes:
            return

        # Determine the appropriate audit action.
        if old_values["is_active"] and not user.is_active:
            action = "RESIDENT_ACCOUNT_SUSPENDED"
            description = (
                f"Suspended resident account {user.username}"
            )

        elif not old_values["is_active"] and user.is_active:
            action = "RESIDENT_ACCOUNT_REACTIVATED"
            description = (
                f"Reactivated resident account {user.username}"
            )

        else:
            action = "RESIDENT_ACCOUNT_UPDATED"
            description = (
                f"Updated resident account {user.username}"
            )

        record_activity(
            actor=self.request.user,
            action=action,
            target_type="User",
            target_id=user.id,
            description=description,
            changes=changes,
        )



class AdminCreateView(CreateAPIView):
    permission_classes = [IsPrivilegedAdmin]
    serializer_class = AdminCreateSerializer

    @transaction.atomic
    def perform_create(self, serializer):
        admin = serializer.save()

        record_activity(
            actor=self.request.user,
            action="ADMIN_ACCOUNT_CREATED",
            target_type="User",
            target_id=admin.pk,
            description=f"Created barangay admin account: {admin.username}.",
            changes={
                "username": admin.username,
                "assigned_barangay": admin.assigned_barangay,
            },
        )


class AdminListView(ListAPIView):
    queryset = User.objects.filter(
        role=Role.ADMIN
    ).order_by("-date_joined")

    permission_classes = [IsPrivilegedAdmin]
    serializer_class = AdminSerializer
    pagination_class = StandardResultsSetPagination


class AdminRetrieveUpdateView(RetrieveUpdateAPIView):
    queryset = User.objects.filter(role=Role.ADMIN)
    permission_classes = [IsPrivilegedAdmin]

    def get_serializer_class(self):
        if self.request.method in ["PUT", "PATCH"]:
            return AdminUpdateSerializer

        return AdminSerializer

    @transaction.atomic
    def perform_update(self, serializer):
        admin = serializer.instance

        old_values = {
            "username": admin.username,
            "first_name": admin.first_name,
            "last_name": admin.last_name,
            "email": admin.email,
            "contact_number": admin.contact_number,
            "assigned_barangay": admin.assigned_barangay,
            "is_active": admin.is_active,
        }

        was_active = admin.is_active

        admin = serializer.save()

        new_values = {
            "username": admin.username,
            "first_name": admin.first_name,
            "last_name": admin.last_name,
            "email": admin.email,
            "contact_number": admin.contact_number,
            "assigned_barangay": admin.assigned_barangay,
            "is_active": admin.is_active,
        }

        changes = {
            field: {
                "old": old_values[field],
                "new": new_values[field],
            }
            for field in old_values
            if old_values[field] != new_values[field]
        }

        if not changes:
            return

        if was_active and not admin.is_active:
            action = "ADMIN_ACCOUNT_SUSPENDED"
            description = f"Suspended barangay admin: {admin.username}."

            changes["suspension_reason"] = admin.suspension_reason
            changes["suspension_detail"] = admin.suspension_detail

        elif not was_active and admin.is_active:
            action = "ADMIN_ACCOUNT_REACTIVATED"
            description = f"Reactivated barangay admin: {admin.username}."

        else:
            action = "ADMIN_ACCOUNT_UPDATED"
            description = f"Updated barangay admin: {admin.username}."

        record_activity(
            actor=self.request.user,
            action=action,
            target_type="User",
            target_id=admin.pk,
            description=description,
            changes=changes,
        )
