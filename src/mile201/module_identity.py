"""Shared validation of installer catalog IDs and the components in an applied receipt."""

RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)),
}


def validate_catalog_id(value: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 255:
        raise ValueError("Invalid catalog ID")
    # Match the installer's portable path rules, also excluding option-like IDs.
    if (
        value.startswith("-") or value.endswith((".", " "))
        or any(ord(char) < 32 or char in '<>:"|?*/\\' for char in value)
        or value.split(".", 1)[0].upper() in RESERVED_NAMES
    ):
        raise ValueError("Invalid catalog ID")
    return value


def _validate_module(name: str, detail: dict) -> None:
    validate_catalog_id(name)
    if detail.get("placement_id", name) != name:
        raise ValueError("Invalid placement")
    binding = detail.get("binding")
    if binding is None:
        catalog = validate_catalog_id(detail.get("catalog_id", name))
        if catalog.casefold() != name.casefold():
            raise ValueError("Unbound alias")
        return
    if not isinstance(binding, dict) or binding.get("placement_id") != name:
        raise ValueError("Invalid binding")
    catalog = validate_catalog_id(binding["catalog_id"])
    if catalog.strip() != catalog or detail.get("catalog_id", catalog) != catalog:
        raise ValueError("Conflicting catalog IDs")


def validate_components(components: list) -> None:
    """Follow the installer module list contract, including explicit aliases and older receipts."""
    if not isinstance(components, list) or not components:
        raise ValueError("Missing components")
    seen = set()
    for item in components:
        if not isinstance(item, dict):
            raise ValueError("Invalid component")
        ref = item["ref"]
        kind = item["kind"]
        detail = item.get("detail", {})
        if not isinstance(ref, str) or not isinstance(detail, dict):
            raise ValueError("Invalid component")
        prefix, _, name = ref.partition(":")
        if (kind not in ("module", "skill", "access_surface") or prefix != kind or not name
                or name.strip() != name or ref.casefold() in seen):
            raise ValueError("Invalid or duplicate component")
        seen.add(ref.casefold())
        if kind == "module":
            _validate_module(name, detail)
        elif "catalog_id" in detail or "placement_id" in detail:
            raise ValueError("Unexpected module identity")
