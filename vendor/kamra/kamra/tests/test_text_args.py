"""kamra/text_args.py: no exposed function takes a list or an object where it takes a text."""

import importlib
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.app import make_form_dict
from frappe.tests import IntegrationTestCase
from werkzeug.test import EnvironBuilder

from kamra import assistant, mcp_tools, text_args

FILTER = {"name": ["!=", "x"]}
SHAPES = (FILTER, ["x"], {}, [])
# how an annotation of text is written, read here apart from the code under test
TEXT = {"str", "str|None", "None|str", "Optional[str]", "typing.Optional[str]"}


def _exposed():
	"""Every whitelisted function of Kamra and of the apps built on it, its modules loaded."""
	apps = {"kamra", *(frappe.get_hooks("kamra_text_argument_apps") or [])}
	for app in apps:
		root = Path(frappe.get_app_path(app))
		for path in root.rglob("*.py"):
			parts = path.relative_to(root).with_suffix("").parts
			if "tests" in parts or "whitelist(" not in path.read_text():
				continue
			importlib.import_module(".".join((app, *(p for p in parts if p != "__init__"))))
	return sorted((fn for fn in frappe.whitelisted if (fn.__module__ or "").split(".")[0] in apps
	               and ".tests." not in fn.__module__), key=_name)


def _name(fn) -> str:
	return f"{fn.__module__}.{fn.__qualname__}"


def _text(annotation) -> bool:
	if annotation is str:
		return True
	return str(annotation).replace(" ", "") in TEXT


class TestTextArgs(IntegrationTestCase):
	def setUp(self):
		self.form = frappe.local.form_dict
		self.addCleanup(lambda: setattr(frappe.local, "form_dict", self.form))
		self.notes = []
		logger = patch.object(text_args.frappe, "logger", lambda *a, **k: SimpleNamespace(error=self.notes.append))
		logger.start()
		self.addCleanup(logger.stop)

	def ask(self, path, body, method="POST"):
		"""The guard on a request that Frappe has read."""
		request = EnvironBuilder(method=method, path=path, base_url="https://hotel.example.test",
		                         data=json.dumps(body), content_type="application/json").get_request()
		with patch.object(frappe.local, "request", request, create=True):
			make_form_dict(request)
			text_args.guard()

	def refused(self, path, body):
		with self.assertRaises(frappe.ValidationError, msg=f"{path} {sorted(body)}") as caught:
			self.ask(path, body)
		self.assertNotIn("!=", str(caught.exception) + self.notes[-1])
		frappe.clear_messages()

	def test_every_exposed_function_refuses_a_list_or_an_object_in_a_text(self):
		functions = _exposed()
		checked = 0
		for fn in functions:
			name = _name(fn)
			# a method of a document's class is reached by other addresses, which the guard does not read
			self.assertNotIn(".", fn.__qualname__, name)
			raw = inspect.unwrap(fn)
			self.assertTrue(raw.__annotations__ == {} or inspect.get_annotations(raw, eval_str=True), name)
			if frappe.override_whitelisted_method(name) != name:
				continue  # the one that replaces it is in the list too
			for param, spec in inspect.signature(fn).parameters.items():
				if spec.kind in (spec.VAR_KEYWORD, spec.VAR_POSITIONAL):
					continue
				if not _text(spec.annotation):
					self.ask(f"/api/method/{name}", {param: FILTER})
					self.ask(f"/api/method/{name}", {param: ["x"]})
					continue
				for shape in SHAPES:
					self.refused(f"/api/method/{name}", {param: shape})
				checked += 1
		self.assertGreater(checked, 1500)

	def test_everything_else_goes_through_as_before(self):
		for fn in _exposed():
			params = [p for p, spec in inspect.signature(fn).parameters.items()
			          if spec.kind not in (spec.VAR_KEYWORD, spec.VAR_POSITIONAL)]
			for value in (5, 2.5, True, None, "", "x", '{"name": ["!=", "x"]}', "2026-12-28"):
				self.ask(f"/api/method/{_name(fn)}", dict.fromkeys(params, value))

	def test_every_address_of_a_function(self):
		body = {"guest": FILTER, "kind": "photo"}
		for path in ("/api/method/{}", "/api/v1/method/{}", "/api/v2/method/{}", "/api/method/{}/", "/api/method/{}/x"):
			self.refused(path.format("kamra.guest_documents.remove_guest_file"), body)
		self.refused("/", {**body, "cmd": "kamra.guest_documents.remove_guest_file"})
		self.refused("/api/method/ping", {**body, "cmd": "kamra.guest_documents.remove_guest_file"})
		# what is not a function of Kamra is for Frappe to answer
		for name in ("kamra.guest_documents.nothing", "kamra.nowhere.f", "nowhere", "frappe.client.get_value"):
			self.ask(f"/api/method/{name}", body)
		self.ask("/api/v2/method/Guest/nothing", body)
		self.ask("/api/resource/Guest", {"filters": "[]", "guest": FILTER})
		self.ask("/api/method/ping", {"cmd": ["x"], **body})
		# ... with nothing of ours in it: a button of the desk with arguments goes by this name
		frappe.clear_messages()
		self.ask("/api/method/run_doc_method", {"cmd": "run_doc_method", "docs": "{}", "method": "x", "args": '{"disable": 1}'})
		self.ask("/api/method/frappe.desk.search.search_link", {"doctype": "Guest", "txt": "x", "query": "", "filters": "{}"})
		self.assertEqual(frappe.get_message_log(), [])

	def test_through_a_function_of_frappe_that_runs_another(self):
		target = "kamra.guest_documents.remove_guest_file"
		self.refused("/api/method/frappe.model.mapper.map_docs",
		             {"method": target, "source_names": json.dumps([FILTER]), "target_doc": "photo"})
		self.refused("/api/method/frappe.model.mapper.map_docs",
		             {"method": target, "source_names": '["GUEST-1"]', "target_doc": FILTER})
		self.refused("/api/method/frappe.desk.treeview.get_all_nodes",
		             {"tree_method": target, "doctype": "x", "parent": "photo", "label": "x", "file": FILTER})
		self.refused("/api/method/frappe.desk.search.search_link",
		             {"query": "kamra.public_api.precheckin_submit", "doctype": "x", "txt": "x", "filters": json.dumps(FILTER)})
		self.refused("/api/method/frappe.client.validate_link_and_fetch",
		             {"query": "kamra.public_api.precheckin_submit", "doctype": "x", "docname": "x", "filters": json.dumps(FILTER)})
		# their own uses go on
		self.ask("/api/method/frappe.model.mapper.map_docs",
		         {"method": target, "source_names": '["GUEST-1"]', "target_doc": "photo"})
		self.ask("/api/method/frappe.desk.search.search_link", {"doctype": "Guest", "txt": "x", "filters": FILTER})
		self.ask("/api/method/frappe.desk.search.search_link",
		         {"doctype": "Guest", "txt": "x", "query": "frappe.core.doctype.user.user.user_query", "filters": FILTER})

	def test_the_functions_of_a_replacement_that_hands_on_its_arguments(self):
		def replacement(property: str, **kwargs):
			"""Hands `kwargs` on to kamra.public_api.book."""

		replacement.__module__ = "kamra.fake"
		real = frappe.get_attr
		with (patch.object(frappe, "override_whitelisted_method",
		                   lambda n: "kamra.fake.replacement" if n == "kamra.public_api.book" else n),
		      patch.object(frappe, "get_attr", lambda n: replacement if n == "kamra.fake.replacement" else real(n))):
			self.refused("/api/method/kamra.public_api.book", {"room_type": FILTER})
			self.refused("/api/method/kamra.public_api.book", {"property": FILTER})
			self.ask("/api/method/kamra.public_api.book", {"child_ages": [4], "addons": [{"addon": "x"}]})

	def test_the_tools_of_the_assistant_and_the_mcp(self):
		tools = [(spec.name, mcp_tools.resolve_endpoint(spec.dotted), spec.parameters) for spec in mcp_tools.TOOLS]
		tools += [(name, assistant._resolve(tool[0]), tool[2]) for name, tool in assistant.TOOLS.items()]
		for name, fn, params in tools:
			taken = inspect.signature(fn).parameters
			for param, schema in params.items():
				if schema.get("type") in ("array", "object"):
					# what a tool offers as a list has to reach its function
					self.assertNotIn(param, text_args.text_params(fn), name)
				elif param in taken and _text(taken[param].annotation):
					with self.assertRaises(frappe.ValidationError, msg=f"{name} {param}"):
						text_args.check_tool(fn, {param: FILTER})
		frappe.clear_messages()

	def test_a_tool_called_with_a_filter_does_not_run(self):
		spec = mcp_tools.BY_NAME["cancel_booking"]
		ran = []

		def cancel(reservation: str, **kwargs):
			ran.append(reservation)

		with (patch.object(mcp_tools, "tool_allowed", return_value=True),
		      patch.object(mcp_tools, "module_allowed", return_value=True),
		      patch(f"kamra.{spec.dotted}", cancel)):
			self.assertRaisesRegex(frappe.ValidationError, "reservation: plain text", mcp_tools.call_tool,
			                       spec, {"reservation": FILTER}, "Kamra Test")
		with (patch.object(assistant, "_tool_allowed", return_value=True),
		      patch.object(assistant, "_execute_tool", lambda *a: ran.append(a))):
			self.assertRaisesRegex(frappe.ValidationError, "reservation: plain text", assistant._run_tool,
			                       "cancel_booking", {"reservation": FILTER}, "Kamra Test")
		self.assertEqual(ran, [])
		frappe.clear_messages()
