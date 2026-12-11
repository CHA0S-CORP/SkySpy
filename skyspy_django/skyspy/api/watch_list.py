"""
Watch list API views.
"""

import logging

from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from skyspy.auth.authentication import APIKeyAuthentication, OptionalJWTAuthentication
from skyspy.auth.permissions import FeatureBasedPermission
from skyspy.models.watch_list import WatchedAircraft
from skyspy.serializers.watch_list import WatchedAircraftSerializer, WatchListImportSerializer

logger = logging.getLogger(__name__)

# Bulk-import ceiling: the list is a hand-curated set, not a dataset.
MAX_IMPORT_ITEMS = 2000


class _WatchInputSerializer(serializers.Serializer):
    """Validates one watch-list entry before the upsert.

    Deliberately NOT the ModelSerializer: its unique-``hex`` validator would
    reject the documented upsert. Lengths mirror the model columns so an
    over-long value is a 400, not a DataError 500.
    """

    hex = serializers.RegexField(r"^~?[0-9A-Za-z]{1,9}$", max_length=10)
    callsign = serializers.CharField(max_length=10, required=False, allow_blank=True, allow_null=True)
    registration = serializers.CharField(max_length=20, required=False, allow_blank=True, allow_null=True)
    type_code = serializers.CharField(max_length=10, required=False, allow_blank=True, allow_null=True)
    notes = serializers.CharField(max_length=2000, required=False, allow_blank=True, allow_null=True)

    def to_internal_value(self, data):
        # Import files exported by older clients use "type" for the type code.
        if isinstance(data, dict) and "type_code" not in data and "type" in data:
            data = {**data, "type_code": data.get("type")}
        return super().to_internal_value(data)

    def validate_hex(self, value):
        return value.upper()

    def defaults(self):
        """Upsert defaults: only the fields the caller actually sent."""
        v = self.validated_data
        return {k: (v[k] or "").strip() for k in ("callsign", "registration", "type_code", "notes") if k in v}


class WatchListViewSet(viewsets.ViewSet):
    """ViewSet for aircraft watch list management.

    Reads follow AUTH_MODE (public in public/hybrid mode); writes
    (create/destroy/import/clear) require authentication outside public mode
    via FeatureBasedPermission (mapped to the 'aircraft' feature).

    Anonymous writes in AUTH_MODE=public are INTENTIONAL (single shared list on
    a public station), hence the explicit ``allow_anonymous_write`` opt-in —
    FeatureBasedPermission otherwise denies anonymous non-SAFE methods.
    """

    authentication_classes = [OptionalJWTAuthentication, APIKeyAuthentication]
    permission_classes = [FeatureBasedPermission]
    allow_anonymous_write = True

    @extend_schema(
        summary="List watched aircraft",
        description="Get all aircraft on the watch list",
        responses={200: WatchedAircraftSerializer(many=True)},
    )
    def list(self, request):
        """List all watched aircraft."""
        queryset = WatchedAircraft.objects.all()
        serializer = WatchedAircraftSerializer(queryset, many=True)
        return Response({"watchList": serializer.data, "count": queryset.count()})

    @extend_schema(
        summary="Add aircraft to watch list",
        description="Add a new aircraft to the watch list",
        request=WatchedAircraftSerializer,
        responses={201: WatchedAircraftSerializer},
    )
    def create(self, request):
        """Add an aircraft to the watch list."""
        data = request.data
        if not isinstance(data, dict):
            return Response({"error": "Expected a JSON object"}, status=status.HTTP_400_BAD_REQUEST)
        data = {k: data.get(k) for k in ("hex", "callsign", "registration", "type_code", "type", "notes") if k in data}
        if isinstance(data.get("hex"), str):
            data["hex"] = data["hex"].strip()
        if not data.get("hex"):
            return Response({"error": "hex is required"}, status=status.HTTP_400_BAD_REQUEST)
        entry = _WatchInputSerializer(data=data)
        entry.is_valid(raise_exception=True)

        # Upsert - update if exists, create if not
        obj, created = WatchedAircraft.objects.update_or_create(
            hex=entry.validated_data["hex"],
            defaults=entry.defaults(),
        )

        serializer = WatchedAircraftSerializer(obj)
        return Response(serializer.data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @extend_schema(
        summary="Remove aircraft from watch list",
        description="Remove an aircraft from the watch list by hex code",
    )
    def destroy(self, request, pk=None):
        """Remove an aircraft from the watch list by hex code."""
        hex_code = pk.upper().strip() if pk else None
        if not hex_code:
            return Response({"error": "hex is required"}, status=status.HTTP_400_BAD_REQUEST)

        deleted, _ = WatchedAircraft.objects.filter(hex=hex_code).delete()
        if deleted:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response({"error": "Aircraft not found in watch list"}, status=status.HTTP_404_NOT_FOUND)

    @extend_schema(
        summary="Import watch list",
        description="Bulk import aircraft to the watch list",
        request=WatchListImportSerializer,
    )
    @action(detail=False, methods=["post"], url_path="import")
    def import_list(self, request):
        """Bulk import aircraft to watch list."""
        items = request.data.get("watchList", [])
        if not isinstance(items, list):
            return Response({"error": "watchList must be an array"}, status=status.HTTP_400_BAD_REQUEST)

        if len(items) > MAX_IMPORT_ITEMS:
            return Response(
                {"error": f"Maximum {MAX_IMPORT_ITEMS} entries per import"}, status=status.HTTP_400_BAD_REQUEST
            )

        added = 0
        updated = 0
        skipped = 0
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("hex"), str):
                item = {**item, "hex": item["hex"].strip()}
            entry = _WatchInputSerializer(data=item)
            # Bad rows (non-object, missing/invalid hex, over-long field) are
            # skipped and counted rather than failing the whole import.
            if not isinstance(item, dict) or not entry.is_valid():
                skipped += 1
                continue

            _, created = WatchedAircraft.objects.update_or_create(
                hex=entry.validated_data["hex"],
                defaults=entry.defaults(),
            )
            if created:
                added += 1
            else:
                updated += 1

        return Response(
            {"added": added, "updated": updated, "skipped": skipped, "total": WatchedAircraft.objects.count()}
        )

    @extend_schema(
        summary="Export watch list",
        description="Export all watched aircraft as JSON",
    )
    @action(detail=False, methods=["get"], url_path="export")
    def export_list(self, request):
        """Export watch list as JSON."""
        from django.utils import timezone

        queryset = WatchedAircraft.objects.all()
        serializer = WatchedAircraftSerializer(queryset, many=True)
        return Response(
            {
                "version": 1,
                "exported": timezone.now().isoformat().replace("+00:00", "Z"),
                "watchList": serializer.data,
                "count": queryset.count(),
            }
        )

    @extend_schema(
        summary="Clear watch list",
        description="Remove all aircraft from the watch list",
    )
    @action(detail=False, methods=["delete"], url_path="clear")
    def clear_list(self, request):
        """Clear the entire watch list."""
        deleted, _ = WatchedAircraft.objects.all().delete()
        return Response({"deleted": deleted})
