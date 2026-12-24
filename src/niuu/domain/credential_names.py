"""What a credential may be called.

Stores and secret injectors build paths and templates from the name, under the
owner's own folder. A name is therefore one plain path segment.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator

# Characters that mean something in a path, a URL or a secret agent template.
_FORBIDDEN = frozenset('/\\%?#"')


class InvalidCredentialNameError(ValueError):
    """A credential name that is not one plain path segment."""


def require_credential_name(name: str) -> str:
    """Return ``name``, or raise when it is not safe as one path segment.

    Raises:
        InvalidCredentialNameError: The name is empty, is ``.`` or ``..``, or holds
            a separator, URL syntax, a quote or a control character.
    """
    if name in ("", ".", "..") or any(
        char in _FORBIDDEN or not char.isprintable() for char in name
    ):
        raise InvalidCredentialNameError(
            f"Invalid credential name {name!r}: use a plain name without "
            '/ \\ % ? # " or control characters. A credential already saved under '
            "such a name has to be removed in the secret store itself."
        )
    return name


def _require_unless_empty(name: str) -> str:
    return require_credential_name(name) if name else name


# For request models and path parameters, so a bad name is a 422 at the edge.
CredentialName = Annotated[str, AfterValidator(require_credential_name)]
# Where an empty value means "use the default name".
OptionalCredentialName = Annotated[str, AfterValidator(_require_unless_empty)]
