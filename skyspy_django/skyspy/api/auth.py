"""
API ViewSets for authentication and user management.

Provides CRUD endpoints for:
- Users
- Roles
- User-Role assignments
- API Keys
- Feature Access configuration
- OIDC Claim Mappings
"""

import logging

from django.contrib.auth.models import User
from django.db import transaction
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from skyspy.api.throttles import AuthRateThrottle
from skyspy.auth.permissions import HasPermission, HasSystemManagePermission, IsSuperAdmin
from skyspy.auth.serializers import (
    APIKeyCreateSerializer,
    APIKeySerializer,
    FeatureAccessSerializer,
    OIDCClaimMappingSerializer,
    RoleSerializer,
    SkyspyUserSerializer,
    UserCreateSerializer,
    UserRoleSerializer,
    UserUpdateSerializer,
    can_grant_role,
    outranks,
    user_permissions,
)
from skyspy.models.auth import (
    DEFAULT_ROLES,
    FEATURE_PERMISSIONS,
    APIKey,
    FeatureAccess,
    OIDCClaimMapping,
    Role,
    SkyspyUser,
    UserRole,
)

logger = logging.getLogger(__name__)


# Shared escalation guards live next to the serializers that also need them.
_user_permissions = user_permissions
_can_grant_role = can_grant_role

# Methods that mutate — only these share the strict login (AuthRateThrottle,
# 5/min) budget. Reads must NOT: the RBAC console fans out several GETs
# (roles + users + api-keys) on every load, which would otherwise 429 itself.
_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _auth_throttle_on_write(view):
    """Apply AuthRateThrottle to mutating requests only."""
    return [AuthRateThrottle()] if view.request.method in _WRITE_METHODS else []


class UserViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing users.

    Requires `users.*` permissions.
    Uses Django User ID for lookups but returns SkyspyUser profile data.
    """

    queryset = SkyspyUser.objects.select_related("user").prefetch_related("user__user_roles__role").all()
    serializer_class = SkyspyUserSerializer
    permission_classes = [IsAuthenticated, HasPermission.with_perms("users.view")]

    def get_throttles(self):
        return _auth_throttle_on_write(self)

    def get_permissions(self):
        if self.action in ["create"]:
            return [IsAuthenticated(), HasPermission.with_perms("users.create")()]
        elif self.action in ["update", "partial_update"]:
            return [IsAuthenticated(), HasPermission.with_perms("users.edit")()]
        elif self.action in ["destroy"]:
            return [IsAuthenticated(), HasPermission.with_perms("users.delete")()]
        elif self.action in ["assign_role", "remove_role"]:
            # These mutate role assignments — gate on edit, not the read default.
            return [IsAuthenticated(), HasPermission.with_perms("users.edit")()]
        return super().get_permissions()

    def get_serializer_class(self):
        if self.action == "create":
            return UserCreateSerializer
        elif self.action in ["update", "partial_update"]:
            return UserUpdateSerializer
        return SkyspyUserSerializer

    def get_object(self):
        """
        Override to look up by Django User ID instead of SkyspyUser ID.
        This aligns with how tests expect to use user.id.
        """
        pk = self.kwargs.get("pk")
        try:
            # Look up by Django User ID
            user = User.objects.get(id=pk)
            return user.skyspy_profile
        except (User.DoesNotExist, SkyspyUser.DoesNotExist):
            from django.http import Http404

            raise Http404("User not found")

    def list(self, request, *args, **kwargs):
        """List all users with count."""
        queryset = self.filter_queryset(self.get_queryset())
        serializer = self.get_serializer(queryset, many=True)
        return Response({"users": serializer.data, "count": len(serializer.data)})

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()

        # Return the created user's profile
        profile = user.skyspy_profile
        output_serializer = SkyspyUserSerializer(profile)
        return Response(output_serializer.data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        """Handle PUT/PATCH updates to user."""
        partial = kwargs.pop("partial", False)
        instance = self.get_object()
        # users.edit must not be an account-takeover path: a non-superuser may
        # not change the password/email/active flag/roles of a superuser or of
        # anyone holding permissions beyond their own.
        if outranks(request.user, instance.user):
            raise PermissionDenied("You cannot modify an account with more privileges than your own")
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)

        # Return full user data using SkyspyUserSerializer
        output_serializer = SkyspyUserSerializer(instance)
        return Response(output_serializer.data)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()

        # Prevent deleting yourself
        if instance.user == request.user:
            return Response({"error": "Cannot delete your own account"}, status=status.HTTP_400_BAD_REQUEST)

        # Prevent deleting superusers unless you're also a superuser
        if instance.user.is_superuser and not request.user.is_superuser:
            return Response({"error": "Cannot delete superuser accounts"}, status=status.HTTP_403_FORBIDDEN)
        if outranks(request.user, instance.user):
            return Response(
                {"error": "Cannot delete an account with more privileges than your own"},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Delete the Django user (cascades to profile)
        instance.user.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"])
    def assign_role(self, request, pk=None):
        """Assign a role to a user."""
        profile = self.get_object()
        role_id = request.data.get("role_id")
        role_name = request.data.get("role")
        expires_at = request.data.get("expires_at")

        if not role_id and not role_name:
            return Response({"error": "Role ID or role name is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            role = Role.objects.get(id=role_id) if role_id else Role.objects.get(name=role_name)
        except Role.DoesNotExist:
            return Response({"error": "Role not found"}, status=status.HTTP_404_NOT_FOUND)

        # Subset rule (same as UserRoleViewSet): never superadmin for a
        # non-superuser, and never a role carrying permissions the caller lacks.
        if role.name == "superadmin" and not request.user.is_superuser:
            return Response({"error": "Cannot assign superadmin role"}, status=status.HTTP_403_FORBIDDEN)
        if not can_grant_role(request.user, role):
            return Response(
                {"error": "You cannot assign a role with permissions you do not hold"},
                status=status.HTTP_403_FORBIDDEN,
            )

        with transaction.atomic():
            user_role, created = UserRole.objects.get_or_create(
                user=profile.user, role=role, defaults={"assigned_by": request.user, "expires_at": expires_at}
            )

            if not created:
                user_role.expires_at = expires_at
                user_role.assigned_by = request.user
                user_role.save()

        # Return assignment data including expires_at
        return Response(
            {
                "message": f'Role "{role.name}" assigned successfully',
                "expires_at": expires_at,
                "assigned_by": request.user.username,
            }
        )

    @action(detail=True, methods=["post"])
    def remove_role(self, request, pk=None):
        """Remove a role from a user."""
        profile = self.get_object()
        role_id = request.data.get("role_id")
        role_name = request.data.get("role")

        if not role_id and not role_name:
            return Response({"error": "Role ID or role name is required"}, status=status.HTTP_400_BAD_REQUEST)

        # Check if the role exists first
        try:
            role = Role.objects.get(id=role_id) if role_id else Role.objects.get(name=role_name)
        except Role.DoesNotExist:
            return Response({"error": "Role not found"}, status=status.HTTP_404_NOT_FOUND)

        # Removing a role is as privileged as granting it: an admin must not be
        # able to strip a superadmin's (or any out-of-reach) role.
        if not can_grant_role(request.user, role):
            return Response(
                {"error": "You cannot remove a role with permissions you do not hold"},
                status=status.HTTP_403_FORBIDDEN,
            )

        filter_kwargs = {"user": profile.user, "role": role}
        deleted, _ = UserRole.objects.filter(**filter_kwargs).delete()

        if deleted:
            return Response({"message": "Role removed successfully"})
        else:
            return Response({"error": "User does not have this role"}, status=status.HTTP_404_NOT_FOUND)


class RoleViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing roles.

    Requires `roles.*` permissions.
    """

    queryset = Role.objects.all()
    serializer_class = RoleSerializer
    permission_classes = [IsAuthenticated, HasPermission.with_perms("roles.view")]

    def get_throttles(self):
        return _auth_throttle_on_write(self)

    def get_permissions(self):
        if self.action in ["create"]:
            return [IsAuthenticated(), HasPermission.with_perms("roles.create")()]
        elif self.action in ["update", "partial_update"]:
            return [IsAuthenticated(), HasPermission.with_perms("roles.edit")()]
        elif self.action in ["destroy"]:
            return [IsAuthenticated(), HasPermission.with_perms("roles.delete")()]
        return super().get_permissions()

    def _guard_grantable_permissions(self, permissions):
        """Reject a role write that grants permissions the caller doesn't hold.

        Without this, anyone with ``roles.edit``/``roles.create`` could author a
        role carrying ``users.delete`` / ``roles.create`` / etc. and assign it —
        escalating past their own permission set. Superusers are unrestricted.
        """
        if permissions is None or self.request.user.is_superuser:
            return
        excess = [p for p in permissions if p not in _user_permissions(self.request.user)]
        if excess:
            raise PermissionDenied(f"Cannot grant permissions you do not hold: {', '.join(excess)}")

    def perform_create(self, serializer):
        self._guard_grantable_permissions(serializer.validated_data.get("permissions"))
        serializer.save()

    def list(self, request, *args, **kwargs):
        """List all roles with count."""
        queryset = self.filter_queryset(self.get_queryset())
        serializer = self.get_serializer(queryset, many=True)
        return Response({"roles": serializer.data, "count": len(serializer.data)})

    def update(self, request, *args, **kwargs):
        """Update a role.

        System roles are editable (permissions / priority / display_name /
        description) so admins can retune the built-ins from the RBAC console — but
        ``name`` and ``is_system`` stay immutable (renaming a system role would
        orphan the ``reset_defaults`` restore path). Use ``reset_defaults`` to put a
        system role back to its shipped ``DEFAULT_ROLES`` permissions.
        """
        partial = kwargs.pop("partial", False)
        instance = self.get_object()

        data = request.data.copy() if hasattr(request.data, "copy") else dict(request.data)
        if instance.is_system:
            # Identity of a built-in role is fixed; only its access is tunable.
            data.pop("name", None)
            data.pop("is_system", None)

        serializer = self.get_serializer(instance, data=data, partial=partial)
        serializer.is_valid(raise_exception=True)
        self._guard_grantable_permissions(serializer.validated_data.get("permissions"))
        self.perform_update(serializer)

        return Response(serializer.data)

    @action(detail=True, methods=["post"])
    def reset_defaults(self, request, pk=None):
        """Restore a built-in system role's permissions/priority to DEFAULT_ROLES.

        The escape hatch for the "system roles are editable" decision: an admin can
        experiment with a built-in role's access and snap it back to the shipped
        defaults. No-op error for custom roles (no default to restore).
        """
        role = self.get_object()
        default = DEFAULT_ROLES.get(role.name)
        if not role.is_system or default is None:
            return Response(
                {"error": "Only built-in system roles can be reset to defaults"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        role.permissions = list(default["permissions"])
        role.priority = default.get("priority", role.priority)
        role.display_name = default.get("display_name", role.display_name)
        role.description = default.get("description", role.description)
        role.save(update_fields=["permissions", "priority", "display_name", "description", "updated_at"])

        return Response(self.get_serializer(role).data)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()

        # Prevent deleting system roles
        if instance.is_system:
            return Response({"error": "Cannot delete system roles"}, status=status.HTTP_403_FORBIDDEN)

        return super().destroy(request, *args, **kwargs)

    @action(detail=False, methods=["post"])
    def initialize_defaults(self, request):
        """
        Initialize default roles.

        Creates the default viewer, operator, analyst, admin, and superadmin roles
        if they don't exist.
        """
        if not request.user.is_superuser:
            return Response({"error": "Only superusers can initialize default roles"}, status=status.HTTP_403_FORBIDDEN)

        created_roles = []
        for role_name, role_data in DEFAULT_ROLES.items():
            role, created = Role.objects.get_or_create(
                name=role_name,
                defaults={
                    "display_name": role_data["display_name"],
                    "description": role_data["description"],
                    "permissions": role_data["permissions"],
                    "priority": role_data["priority"],
                    "is_system": True,
                },
            )
            if created:
                created_roles.append(role_name)

        if created_roles:
            return Response({"message": f"Created {len(created_roles)} default roles", "roles": created_roles})
        else:
            return Response({"message": "All default roles already exist"})


class UserRoleViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing user-role assignments.
    """

    queryset = UserRole.objects.select_related("user", "role", "assigned_by").all()
    serializer_class = UserRoleSerializer
    permission_classes = [IsAuthenticated, HasPermission.with_perms("users.edit")]

    def get_queryset(self):
        """Filter queryset based on query parameters."""
        queryset = super().get_queryset()

        # Filter by user_id
        user_id = self.request.query_params.get("user_id")
        if user_id:
            queryset = queryset.filter(user_id=user_id)

        # Filter by role_id
        role_id = self.request.query_params.get("role_id")
        if role_id:
            queryset = queryset.filter(role_id=role_id)

        return queryset

    def list(self, request, *args, **kwargs):
        """List all user role assignments."""
        queryset = self.filter_queryset(self.get_queryset())
        serializer = self.get_serializer(queryset, many=True)
        return Response({"assignments": serializer.data, "count": len(serializer.data)})

    def perform_create(self, serializer):
        role = serializer.validated_data.get("role")
        if role and not _can_grant_role(self.request.user, role):
            raise PermissionDenied("You cannot assign a role with permissions you do not hold")
        serializer.save(assigned_by=self.request.user)

    def perform_update(self, serializer):
        role = serializer.validated_data.get("role") or serializer.instance.role
        if role and not _can_grant_role(self.request.user, role):
            raise PermissionDenied("You cannot assign a role with permissions you do not hold")
        serializer.save(assigned_by=self.request.user)

    def perform_destroy(self, instance):
        if not _can_grant_role(self.request.user, instance.role):
            raise PermissionDenied("You cannot remove a role with permissions you do not hold")
        instance.delete()


class APIKeyViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing API keys.

    In admin context (/api/v1/admin/api-keys/), requires users.view permission.
    """

    serializer_class = APIKeySerializer
    permission_classes = [IsAuthenticated, HasPermission.with_perms("users.view")]

    def get_throttles(self):
        return _auth_throttle_on_write(self)

    def get_queryset(self):
        """Get queryset with optional filtering."""
        queryset = APIKey.objects.select_related("user").all()

        # Filter by user_id
        user_id = self.request.query_params.get("user_id")
        if user_id:
            queryset = queryset.filter(user_id=user_id)

        return queryset

    def get_serializer_class(self):
        if self.action == "create":
            return APIKeyCreateSerializer
        return APIKeySerializer

    def _require_key_owner(self, api_key):
        """Only the key's owner or a superuser may change/rotate/revoke it.

        A key authenticates AS its owner, so letting any ``users.view`` holder
        regenerate or re-scope someone else's key hands them that account
        (including a superuser's). Listing stays open to ``users.view``.
        """
        user = self.request.user
        if api_key.user_id != user.id and not user.is_superuser:
            raise PermissionDenied("Only the key owner or a superuser can modify this API key")

    def _require_key_revoker(self, api_key):
        """Revoking is weaker than rotating: it yields no credential.

        The owner and superusers may always revoke. A user manager
        (``users.edit``) may revoke the key of an account that does not outrank
        them, so an admin can cut off a compromised operator key but cannot
        disable a superuser's.
        """
        user = self.request.user
        if api_key.user_id == user.id or user.is_superuser:
            return
        try:
            can_manage = user.skyspy_profile.has_permission("users.edit")
        except (SkyspyUser.DoesNotExist, AttributeError):
            can_manage = False
        if not can_manage or outranks(user, api_key.user):
            raise PermissionDenied("You cannot revoke this API key")

    def perform_update(self, serializer):
        self._require_key_owner(serializer.instance)
        serializer.save()

    def list(self, request, *args, **kwargs):
        """List all API keys."""
        queryset = self.filter_queryset(self.get_queryset())
        serializer = self.get_serializer(queryset, many=True)
        return Response({"api_keys": serializer.data, "count": len(serializer.data)})

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        api_key = serializer.save()

        # Return key with the raw key (only shown once)
        output_serializer = APIKeySerializer(api_key)
        data = output_serializer.data
        data["key"] = api_key.key  # Include raw key

        return Response(data, status=status.HTTP_201_CREATED)

    def destroy(self, request, *args, **kwargs):
        """Delete/revoke an API key - marks as inactive instead of deleting."""
        instance = self.get_object()
        self._require_key_revoker(instance)
        instance.is_active = False
        instance.save(update_fields=["is_active"])
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"])
    def regenerate(self, request, pk=None):
        """Regenerate an API key."""
        api_key = self.get_object()

        self._require_key_owner(api_key)

        # Generate new key
        key, key_hash, key_prefix = APIKey.generate_key()
        api_key.key_hash = key_hash
        api_key.key_prefix = key_prefix
        api_key.save()

        return Response(
            {
                "message": "API key regenerated",
                "key": key,
                "key_prefix": key_prefix,
            }
        )


class FeatureAccessViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing feature access configuration.

    Requires admin permissions.
    """

    queryset = FeatureAccess.objects.all()
    serializer_class = FeatureAccessSerializer
    # Feature-access config gates public/private visibility of EVERY feature, so
    # require system.manage (admin/superadmin) — not the looser IsAdminUser, which
    # also let a roles.view-only user rewrite it.
    permission_classes = [IsAuthenticated, HasSystemManagePermission]
    lookup_field = "feature"

    def list(self, request, *args, **kwargs):
        """List all feature access configurations."""
        queryset = self.filter_queryset(self.get_queryset())
        serializer = self.get_serializer(queryset, many=True)
        return Response({"features": serializer.data, "count": len(serializer.data)})

    def perform_update(self, serializer):
        serializer.save(updated_by=self.request.user)

    @action(detail=False, methods=["post"])
    def initialize_defaults(self, request):
        """
        Initialize default feature access configuration.

        Creates FeatureAccess entries for all features with default settings.
        """
        created_features = []
        for feature in FEATURE_PERMISSIONS:
            _, created = FeatureAccess.objects.get_or_create(
                feature=feature,
                defaults={
                    "read_access": "authenticated",
                    "write_access": "permission",
                    "is_enabled": True,
                },
            )
            if created:
                created_features.append(feature)

        if created_features:
            return Response(
                {"message": f"Created {len(created_features)} feature access entries", "features": created_features}
            )
        else:
            return Response({"message": "All feature access entries already exist"})


class OIDCClaimMappingViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing OIDC claim mappings.

    Maps OIDC claims to roles for automatic role assignment.
    """

    queryset = OIDCClaimMapping.objects.select_related("role").all()
    serializer_class = OIDCClaimMappingSerializer
    permission_classes = [IsAuthenticated, IsSuperAdmin]

    def list(self, request, *args, **kwargs):
        """List all OIDC claim mappings."""
        queryset = self.filter_queryset(self.get_queryset())
        serializer = self.get_serializer(queryset, many=True)
        return Response({"mappings": serializer.data, "count": len(serializer.data)})
