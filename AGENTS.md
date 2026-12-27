# AGENTS.md

## Overview

promptantic fills Pydantic v2 models (or any JSON Schema / Python type pydantic can
describe) interactively in the terminal. A schema becomes a UI-independent form tree,
rendered either as a Textual form below the prompt or as one prompt-toolkit prompt per
field; the finished value is validated by pydantic (types) or jsonschema (schemas).
`ModelCreator` goes the other way: the user designs a model as a `ModelSpec`, which becomes
a pydantic class. Used as a library by other projects (e.g. agentpool), so keep the public
API stable.

## Architecture

- `src/promptantic/__init__.py`: public API: `fill`, `target_for`, `FormTarget`,
  `FormCancelledError`, `FormValidationError`, `SchemaError`, `ModelGenerator`,
  `ModelCreator`, `ModelSpec`, `FieldSpec`, `PromptanticError`, `SKIP_PROMPT_KEY`.
- `src/promptantic/api.py`: `fill(target, title=, initial=, ui=)`: picks the renderer
  (`textual` when installed and stdin/stdout/stderr are TTYs, else `sequential`).
- `src/promptantic/form/`: the core, no UI.
  - `target.py`: `FormTarget[T]` (schema + `validate()`); `target_for()` for a JSON Schema
    (jsonschema Draft 2020-12, formats checked, gives a dict) or a Python type (pydantic
    `TypeAdapter`, gives an instance). Validation problems become `Issue`s (path +
    message) in a `FormValidationError`. Renderers build the form from `form_schema()`: the
    schema with what `default_factory` functions give (called once per opened form), as far
    as the form's data becomes the same value again. `start(initial)` gives the starting value
    and the union variants of the instances in it. `FormTarget.python_patterns` is set for
    Python types only (see Pitfalls).
  - `build.py`: `build_form(schema)`: JSON Schema -> node tree (`$ref`s via `referencing`,
    `allOf` merged, `anyOf`/`oneOf` as unions or choices, nullable forms, `prefixItems`,
    `additionalProperties`/`patternProperties`). `readOnly` or `skip_prompt`
    (`json_schema_extra`) marks a field as not asked.
  - `nodes.py`: the node types (`StringNode`, `NumberNode`, `BooleanNode`, `ChoiceNode`,
    `ArrayNode`, `TupleNode`, `ObjectNode` with `properties` / `additional` / `is_map`,
    `UnionNode`, `NullNode`, `AnyNode`), `Meta`, and `UNSET` ("no value", unlike `None`).
    Nested parts are built lazily, so recursive schemas work; one that can't be built
    becomes an `AnyNode`.
  - `values.py`: `parse_text()` (input text -> value), `field_errors()` (one field's
    own constraints, shown while typing), `variant_index()` (the union variant a starting
    value belongs to, used by both renderers), `choice_index()` (use it to look up a choice:
    `True == 1` in Python, but not in JSON) and `format_checker()` (jsonschema's format
    checks plus lenient `date-time` / `time` / `uri` checks, which jsonschema only has
    with its optional extras).
  - `check.py`: `check_schema()`: raises `SchemaError` for a JSON Schema with mistakes that
    would only show while the form is filled (wrong types of keywords, `$ref`s that lead
    nowhere or in circles).
  - `validator.py`: `schema_validator()`: jsonschema's validator for a checked schema, with
    `matches_pattern()` (of `values.py`) for its patterns and without loading `$ref`s.
  - `picked.py`: which variants of unions the parts of a value belong to (`Picked`: by path):
    the ones the user picked, and those of defaults (`default_picks(node)`) and starting
    instances. `target.py` validates these parts with the member's own core schema first
    (`x-variant` numbers them), so that pydantic doesn't pick another one by the value.
    Renderers start with them and pass them to `validate(value, picked)`. Data has no type:
    for it, `variant_index()` guesses, and a guess isn't passed. A pick is never dropped
    silently: a validator that rejects it, or can't handle it, is an error.
- `src/promptantic/sequential.py`: `fill_sequential()`: walks the tree with one
  prompt-toolkit prompt per field (`_Asker`); lists/maps ask "Add ...?", unions and choices
  are numbered lists. After the last field the whole value is validated; on issues they
  are listed and the form is asked again with everything entered as the defaults.
- `src/promptantic/textual/`: `editors.py` (one `Editor` widget per node kind,
  `make_editor()`), `view.py` (`FormView` widget, `FormScreen` modal, `fill_inline()`
  inline app).
- `src/promptantic/generator.py`: `ModelGenerator`, the classic API as a thin wrapper
  around `fill` (constructor options are ignored). `apopulate(instance)` starts from the
  instance. `initial_values()` gives its values as data (secrets unmasked:
  `model_dump(mode="json")` would turn them into `"**********"`).
- `src/promptantic/model_spec.py`: `ModelSpec` / `FieldSpec` (a model described as data,
  itself filled with `fill`), `json_schema()` and `model_class()` (`create_model`).
  Validators reject bad defaults (also list items and nested fields that don't fit),
  field names pydantic doesn't allow and duplicate names during the form, not in
  `model_class()`. Defaults are validated into the field's type (`validate_default`).
- `src/promptantic/creator.py`: `ModelCreator` (`acreate`, `acreate_instance`): fills a
  `ModelSpec`, builds the class.
- `src/promptantic/exceptions.py`: `PromptanticError` (and legacy subclasses).

## Where to look

| Task | File |
| --- | --- |
| Support a schema construct / type | `src/promptantic/form/build.py` (+ a node in `nodes.py`, editors in both renderers) |
| Input parsing, per-field checks | `src/promptantic/form/values.py` |
| Final validation, issue paths | `src/promptantic/form/target.py` |
| Prompt-per-field UI | `src/promptantic/sequential.py` |
| Textual UI | `src/promptantic/textual/` |
| Interactive model definition | `src/promptantic/model_spec.py`, `src/promptantic/creator.py` |
| Manual demo of many types | `scripts/test.py` (interactive) |
| Tests | `tests/form/` (tree, values), `tests/test_sequential.py`, `tests/textual/` (Textual pilot; skipped without textual), `tests/test_model_spec.py` |

## Commands

```bash
uv sync --all-extras                 # setup (default groups: dev, lint, docs)
uv run pytest -n auto                # tests (addopts deselect -m slow), parallel like CI
uvx ruff check . && uvx ruff format --check .
uv run ty check                      # type check (src only, warnings fail CI)
uv run deptry src                    # dependency check
uv run mknodes build                 # docs (also: uv run duty build / serve)
uv build
```

`duties.py` wraps these (`duty test`, `duty lint`, `duty lint_check`, `duty build`,
`duty serve`, `duty update`, `duty version`). Pre-commit hooks run ruff, tombi and ty on
commit, pytest on push (`prek install` sets up all hook types).

## Conventions

- Python >= 3.14, no `from __future__ import annotations` (PEP 649; banned via ruff TID251), Google docstrings, line length 100,
  ruff with preview formatting (Markdown code blocks in README are formatted too).
- `import datetime as dt` (ruff ICN001).
- Type checking is ty, not mypy: use `# ty: ignore[rule]` sparingly, no `# type: ignore`.
- Tests are async (`asyncio_mode = "auto"`). Sequential forms are driven with
  `prompt_toolkit.input.create_pipe_input()` + `PromptSession(input=pipe,
  output=DummyOutput())` passed as `fill_sequential(session=...)`; wrap them in
  `asyncio.wait_for` (input the form doesn't accept is asked again forever). Textual forms
  use `App.run_test()` / pilot.
- A form that is accepted unchanged changes no value and adds none (a field without a
  starting value is left out, or `null` if it's required), and both renderers give the same
  result. `test_an_unchanged_form_changes_nothing` checks this for every kind of node:
  add new ones to its `KINDS`.
- pytest config lives in the native `[tool.pytest]` table (pytest 9); markers:
  `slow`, `unit`, `integration`.

## Pitfalls

- Copier-managed project (`.copier-answers.yml`, template `copier-phil65`): workflows,
  `duties.py`, `.pre-commit-config.yaml`, `mkdocs.yml` and most of `pyproject.toml` come
  from the template. Add dependencies only below the `# Only add below (Copier)` markers.
- Docs use the mknodes default site: README.md is the index page, the API pages
  are generated; `docs/` is intentionally empty. Avoid self-imports such as
  `from promptantic import X` inside `promptantic/x.py` (griffe reports cyclic aliases
  and the docs build fails).
- Anything that prompts without a pipe input (or outside `run_test()`) hangs or fails in CI.
- `initial` is an instance, or JSON-like (what the form shows and edits) and keyed like the
  schema's properties (aliases). Prefer the instance: its data, also from
  `promptantic.generator.initial_values()`, doesn't say which members of unions it has, and
  `model_dump(mode="json")` masks secrets and uses field names.
- Schemas may come from somebody else (e.g. an agent's request in a host app). Text from a
  schema, values and messages go to widgets as `Content(plain_text(...))` (`_content()` in
  `editors.py`; a `str` would be parsed as markup) and to the terminal through
  `plain_text()`; patterns are checked with `matches_pattern()`, not `re` (which it only
  falls back to with `python=True`, for patterns of Python types). In containers
  use `child_editor()`, not `make_editor()`: it leaves nested parts closed or switched off
  until they're needed, so recursive schemas come to an end.
- `promptantic.form.target` / `values` list `jsonschema` in `__lazy_modules__` (PEP 810,
  imported on first use on 3.15+): don't use jsonschema names at module level there.
