"""A parameter that takes a text never gets a list or an object.

A database filter where a name is expected (`{"guest": {"name": ["!=", "x"]}}`) reaches
every record it matches. Frappe checks the types of what a call sends, but not in the
modules with `from __future__ import annotations`: there an annotation is a text, and it
skips those. This is the check for all of them, in one place:

- `guard` (before_request): the function the request names, by its address or by `cmd`,
  with the one that replaces it (override_whitelisted_methods), and the one a function of
  Frappe is asked to run (a link search, a tree, a mapper).
- `check_tool`: the assistant and the MCP call the same functions with no request.

Only a list or an object in a parameter annotated `str` or `str | None` is refused: a
number, a date or an empty value pass as they did. One that takes a list says so in its
annotation (`str | list`).
"""

from __future__ import annotations

import inspect
import json
import re
from functools import cache
from types import NoneType, UnionType
from typing import Any, Union, get_args, get_origin, get_type_hints

import frappe
from frappe import _

_METHOD = re.compile(r"^/api/(?:v1/)?method/([^/]+)")
_METHOD_V2 = re.compile(r"^/api/v2/method/([^/]+)(?:/([^/]+))?/?$")

# the functions of Frappe that run another one: where they are told which, and what
# they hand it by position (a search's filters are its sixth argument)
_SEARCH = ("query", (None, None, None, None, None, "filters"))
_RUNNERS: dict[str, tuple[str, tuple[str | None, ...]]] = {
	"frappe.desk.search.search_link": _SEARCH,
	"frappe.desk.search.search_widget": _SEARCH,
	"frappe.client.validate_link_and_fetch": _SEARCH,
	"frappe.desk.treeview.get_all_nodes": ("tree_method", ()),
	"frappe.model.mapper.map_docs": ("method", ("source_names", "target_doc", "args")),
}
# what of that comes written as JSON: Frappe reads it before handing it over
_AS_JSON = frozenset({"filters", "source_names", "args"})


def guard() -> None:
	"""before_request: refuse the call before the function it names is run."""
	form = frappe.local.form_dict
	if not (_with_shape(form) or _AS_JSON & form.keys()):
		return  # nearly every call: nothing in it is a list or an object
	name = _called(form)
	if not name:
		return
	for fn in _functions(name):
		if bad := _misshapen(fn, form):
			_refuse(fn, bad)
	if runner := _RUNNERS.get(name):
		_guard_runner(form, *runner)


def check_tool(fn, args: dict) -> None:
	"""The same for a tool of the assistant or the MCP, which calls `fn` with no request.
	It names the argument, so the model can correct its call."""
	if bad := _misshapen(fn, args):
		frappe.throw(f"{', '.join(sorted(bad))}: plain text expected, not a list or an object.",
		             frappe.ValidationError)


@cache
def text_params(fn) -> frozenset[str]:
	"""The parameters of `fn` that take only a text, or nothing. Worked out once per process."""
	try:
		hints = get_type_hints(inspect.unwrap(fn))
	except Exception:
		return frozenset()  # tests/test_text_args.py: none of the exposed functions gets here
	return frozenset(
		name for name, param in inspect.signature(fn).parameters.items()
		if _is_text(hints.get(name)) and not isinstance(param.default, list | dict)
		and param.kind not in (param.VAR_POSITIONAL, param.VAR_KEYWORD))


def _is_text(hint: Any) -> bool:
	if get_origin(hint) in (Union, UnionType):
		return set(get_args(hint)) == {str, NoneType}
	return hint is str


def _with_shape(values: dict) -> list[str]:
	return [key for key, value in values.items() if isinstance(value, list | dict)]


def _misshapen(fn, values: dict) -> list[str]:
	shaped = _with_shape(values)
	return [key for key in shaped if key in text_params(fn)] if shaped else []


def _called(form: dict) -> str | None:
	"""The function this request runs, as Frappe reads it: `cmd` first (frappe.app.application)."""
	if cmd := form.get("cmd"):
		return cmd if isinstance(cmd, str) else None
	path = frappe.local.request.path
	if match := _METHOD.match(path):
		return match.group(1)
	if not (match := _METHOD_V2.match(path)):
		return None
	first, method = match.groups()
	if not method:
		return first
	# /api/v2/method/<DocType>/<function of its module>
	from frappe.modules.utils import load_doctype_module
	try:
		return f"{load_doctype_module(first).__name__}.{method}"
	except Exception:
		return None  # Frappe answers for what does not exist


def _functions(name: str) -> list:
	"""The function of Kamra, or of an app built on it, that a name runs. One that replaces
	another and takes `**kwargs` hands them on to the one it replaces: that one too."""
	actual = frappe.override_whitelisted_method(name)
	fn = _ours(actual)
	if not fn:
		return []
	if actual != name and any(p.kind == p.VAR_KEYWORD for p in inspect.signature(fn).parameters.values()):
		return [fn, *filter(None, [_ours(name)])]
	return [fn]


def _ours(name: str):
	apps = {"kamra", *(frappe.get_hooks("kamra_text_argument_apps") or [])}
	# not asked for the rest: for a name of no app (`run_doc_method`, every button of the desk) get_attr
	# leaves "App … is not installed" in the answer, though the call goes well
	if name.split(".")[0] not in apps:
		return None
	try:
		fn = frappe.get_attr(name)
	except Exception:
		return None  # Frappe answers for what does not exist
	if not inspect.isfunction(fn):
		return None
	return fn if (fn.__module__ or "").split(".")[0] in apps else None


def _guard_runner(form: dict, says: str, places: tuple[str | None, ...]) -> None:
	target = form.get(says)
	for fn in _functions(target) if isinstance(target, str) else []:
		bad = _misshapen(fn, form)  # a tree hands the rest of the call by name
		for param, key in zip(inspect.signature(fn).parameters, places, strict=False):
			value = _read(form.get(key)) if key in _AS_JSON else form.get(key)
			# a mapper runs once for each of its `source_names`
			values = value if key == "source_names" and isinstance(value, list) else [value]
			if param in text_params(fn) and any(isinstance(v, list | dict) for v in values):
				bad.append(param)
		if bad:
			_refuse(fn, bad)


def _read(value):
	if not isinstance(value, str):
		return value
	try:
		return json.loads(value)
	except ValueError:
		return value


def _refuse(fn, params: list[str]) -> None:
	"""Which function and parameters, to logs/kamra.text_args.log (level error: Frappe keeps
	nothing lower in production); never what was sent, there or in the answer."""
	frappe.logger("kamra.text_args").error(
		f"{fn.__module__}.{fn.__qualname__}: list or object in {', '.join(sorted(set(params)))}"
		f" user={getattr(getattr(frappe.local, 'session', None), 'user', None)}")
	frappe.throw(_("The request could not be read. Reload the page and try again."), frappe.ValidationError)
