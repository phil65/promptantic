"""``ModelGenerator``: the classic API, now a thin wrapper around :func:`promptantic.fill`."""

import asyncio
from typing import Any, overload

from pydantic import BaseModel
from pydantic_core import to_jsonable_python

from promptantic.api import fill
from promptantic.form.target import unmask_secrets


def initial_values(model: BaseModel) -> dict[str, Any]:
    """The instance's values as form starting values, with secrets unmasked.

    ``model_dump(mode="json")`` masks ``SecretStr`` / ``SecretBytes`` as
    ``"**********"``; accepting such a default would replace the real secret. The
    forms show secret fields masked anyway. Keys are the validation aliases, like the
    form's properties (the model's JSON Schema); fields with ``exclude=True`` are kept.
    """
    return to_jsonable_python(unmask_secrets(model))


class ModelGenerator:
    """Fill a pydantic model interactively; prefer :func:`promptantic.fill`.

    The constructor's options (``style``, ``show_progress``, ...) belonged to the old
    prompt-per-type implementation and are accepted but ignored.
    """

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    @overload
    async def apopulate[M: BaseModel](self, model: type[M]) -> M: ...
    @overload
    async def apopulate[M: BaseModel](self, model: M) -> M: ...
    async def apopulate[M: BaseModel](self, model: type[M] | M) -> M:
        """An instance of ``model``; given an instance, its values are the starting values."""
        if isinstance(model, BaseModel):
            return await fill(type(model), initial=initial_values(model))
        return await fill(model)

    @overload
    def populate[M: BaseModel](self, model: type[M]) -> M: ...
    @overload
    def populate[M: BaseModel](self, model: M) -> M: ...
    def populate[M: BaseModel](self, model: type[M] | M) -> M:
        """Like :meth:`apopulate`, for code that isn't async."""
        return asyncio.run(self.apopulate(model))
