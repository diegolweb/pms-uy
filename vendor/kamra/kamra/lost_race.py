"""A request the database dropped because another one was saved at the same moment is made again.

MariaDB drops the whole transaction of one of two requests that meet (1020 "Record has changed since last read",
1213 a deadlock); Frappe raises both as QueryDeadlockError. Nothing of it was written, so it can start over - unless it
already asked something of somebody outside (a gateway, a fiscal service, a lock system), which no rollback undoes.

One that waited for another longer than the database lets it (1205, QueryTimeoutError; 50 s) is not made again: whoever
asked has waited enough. The database drops only the statement that waited, so what came before it is undone here.
"""

import random
import time
from collections import Counter
from contextlib import contextmanager
from functools import wraps

import frappe

ATTEMPTS = 3
LOST = (frappe.QueryDeadlockError, frappe.QueryTimeoutError)
NOTHING_BOOKED = "The booking system was busy. Nothing was booked; please try again."
NOTHING_SAVED = "The system was busy. Nothing was saved; please try again."
ONLY_SENT = "The message already went out, but the system was busy and nothing else was saved."
ONLY_KEYS = "The keys were already made, but the system was busy and nothing else was saved."


def no_way_back() -> None:
	"""Call it right before asking anything of somebody outside, or before a commit that must not be repeated: from here
	on a lost transaction is an error, never a second go."""
	frappe.flags.kamra_no_way_back = True


@contextmanager
def can_go_again():
	"""What is asked of somebody outside meanwhile can be asked again in another go: it leaves nothing there (a list that
	is read), or `once` remembers it. A no_way_back() on the way to it does not count."""
	before = frappe.flags.kamra_no_way_back
	try:
		yield
	finally:
		frappe.flags.kamra_no_way_back = before


def once(key: tuple, ask, only: str = ONLY_SENT):
	"""What somebody outside answers to something that must not go out twice (a message to a guest, a key): `ask` gives
	(whether it went, the rest of its answer) and never raises. Another go of the same request gets that answer and asks
	nothing, so what Kamra keeps of it is written again. `key`: what is asked and to whom; the second time in one go, it
	is another one. `only`: what whoever asked reads if it went and every go was lost. Where nobody makes a second go,
	there is no way back from it."""
	goes = frappe.flags.kamra_goes
	if goes is None:
		no_way_back()
		return ask()
	goes.asked[key] += 1
	nth = (key, goes.asked[key])
	if nth not in goes.answers:
		with can_go_again():
			goes.answers[nth] = ask()
		if goes.answers[nth][0]:
			goes.only = only
	return goes.answers[nth]


def if_lost(method: str, **kwargs) -> None:
	"""`method` (its dotted name) writes what stays true outside though this go is lost: it runs only when no other go
	comes, and may run more than once."""
	if frappe.flags.kamra_goes is not None:
		frappe.flags.kamra_goes.if_lost.append((method, kwargs))


@contextmanager
def several_goes():
	"""For whoever makes something again: what `once` and `if_lost` remember meanwhile. start(goes) at the start of each."""
	before = frappe.flags.kamra_goes
	goes = frappe.flags.kamra_goes = frappe._dict(answers={}, asked=Counter(), if_lost=[])
	try:
		yield goes
	finally:
		frappe.flags.kamra_goes = before


def start(goes) -> None:
	goes.asked.clear()
	goes.if_lost.clear()


def went_out(goes) -> bool:
	return any(answer[0] for answer in goes.answers.values())


def _keep_what_stays(goes) -> None:
	"""The last go is lost and rolled back: what if_lost was told. Whoever asked has waited enough, so it waits little; if
	whatever was in the way is still there, a worker writes it: `method` is a job_goes_again."""
	if not goes.if_lost:
		return
	stays = list(goes.if_lost)
	wait = frappe.db.sql("select @@innodb_lock_wait_timeout")[0][0]
	frappe.db.sql("set session innodb_lock_wait_timeout = 3")
	try:
		for _go in range(2):
			try:
				for method, kwargs in stays:
					frappe.get_attr(method)(**kwargs)
				frappe.db.commit()  # nosemgrep: frappe-manual-commit -- the request was lost and ends in an error; this is already so outside
				return
			except LOST:
				frappe.db.rollback()
		for method, kwargs in stays:
			frappe.enqueue(method, **kwargs)
	except Exception:
		frappe.db.rollback()
	finally:
		frappe.db.sql("set session innodb_lock_wait_timeout = %s", (wait,))


def job_goes_again(fn):
	"""For a job of the queue that nobody picks up later: when the database dropped its transaction, or it waited too
	long, Frappe's worker makes it again from the start (up to 5 times, each after a longer wait). On its own Frappe does so
	only for errors that are not LOST, and the job ends in the Error Log, undone.

	Only when the queue runs `fn` itself: called from a screen, another job or a test, the error is the one it was. What
	`fn` asks of somebody outside before it may be lost is asked again: it must leave there what the first time did."""
	name = f"{fn.__module__}.{fn.__qualname__}"

	@wraps(fn)
	def wrapper(*args, **kwargs):
		if (getattr(frappe.local, "job", None) or {}).get("method") != name:
			return fn(*args, **kwargs)
		_as_who_asked()
		try:
			return fn(*args, **kwargs)
		except LOST as e:
			frappe.flags.kamra_job_goes_again = True
			raise frappe.RetryBackgroundJobError(f"{name}: {type(e).__name__}") from e
	return wrapper


def _as_who_asked() -> None:
	"""Frappe makes a job again as Administrator: whoever asked for it is in the queue's own record of it."""
	from rq import get_current_job

	job = get_current_job()
	user = job.kwargs.get("user") if job else None
	if user and user != frappe.session.user:
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- the user the job was queued by, as Frappe sets it on the first go


def after_job(**kwargs) -> None:
	"""hooks.after_job. Frappe ends a job it made again by reading `frappe.local.job`, which the last go took with it: the
	queue had it as failed, done and saved as it was."""
	if getattr(frappe.local, "job", None) is None:
		from frappe.utils import CallbackManager
		frappe.local.job = frappe._dict(after_job=CallbackManager())


def wait_turn(property: str | None) -> None:
	"""The first thing a request does that goes on to write over a stay and its bills: wait for the property's row, as a
	booking does, and only then read. The order is the property, the stay, its bills: a check-out that held a stay and then
	asked for the property met the booking that held the property and was reading the stays (1213). And what it reads is of
	after the wait, so the counters that the one before moved are not news to it (1020), however many are in line.

	Nothing for a request that has written something: that cannot start over."""
	if not property or frappe.db.transaction_writes:
		return
	from kamra.kamra.doctype.reservation.reservation import lock_property_for_inventory
	frappe.db.rollback()  # what was read so far, to know who asks and for which property
	lock_property_for_inventory(property)


def only_its_rows() -> None:
	"""The first thing a request does that looks for something in every table and changes it: the transaction that starts
	here, and no later one, keeps the rows it changes and lets go of the ones it only reads on its way (READ COMMITTED).
	In the usual level every row of every table would stay taken to the end: nobody could save, and one row that somebody
	else changed meanwhile would lose it all. It still waits for a row that somebody is changing, to see how it ends.
	Each statement then sees what others saved before it, so whoever uses it takes first, FOR UPDATE, the row it decides on.

	Nothing for a request that has written something: that cannot start over."""
	if frappe.db.transaction_writes:
		return
	usual = frappe.db.sql("select @@session.transaction_isolation")[0][0]
	frappe.db.sql("set session transaction_isolation = 'READ-COMMITTED'")  # of the next one: this one is already open
	try:
		frappe.db.rollback()
	finally:
		frappe.db.sql("set session transaction_isolation = %s", (usual,))


def stay_property(reservation: str, *args, **kwargs) -> str | None:
	return frappe.db.get_value("Reservation", reservation, "property")


def folio_property(folio: str, *args, **kwargs) -> str | None:
	# or a group's, whose bill the payment opens (group_money.bill_to_pay)
	return frappe.db.get_value("Folio", folio, "property") or frappe.db.get_value("Group Booking", folio, "property")


def asked_property(property: str, *args, **kwargs) -> str:
	return property


def property_of(doctype: str, arg: str):
	"""For `turn`: the property of the `doctype` record that the first argument of the endpoint, `arg`, names."""
	def asked(*args, **kwargs) -> str | None:
		name = args[0] if args else kwargs.get(arg)
		return frappe.db.get_value(doctype, name, "property") if name and isinstance(name, str) else None
	return asked


def retry_lost_race(fn=None, *, entry_only: bool = True, refusal: str | None = None, turn=None,
                    asks_again: bool = False, its_rows: bool = False):
	"""Run `fn` again, twice at most and after a short wait, when the database dropped its transaction. Only that error,
	and never past no_way_back() or a commit.

	entry_only: only when `fn` is what the request asked for. Called from inside another operation it runs as it is: the
	rollback would take what that one had written or locked. False is for an endpoint that commits part of its work and
	says itself when there is no way back (public_api.book).

	refusal: what whoever asked reads when every go was lost, or one waited too long, and nothing of it was kept. An endpoint that runs whole
	(entry_only) always has one: NOTHING_SAVED if it names no other.

	A go whose loss somebody inside caught and walked past is lost too: what was written before it is gone, and only the
	rest would be kept (_whole).

	turn: from what `fn` was asked, the property each go waits for first (wait_turn).

	asks_again: for an endpoint that asks the gateway for a new payment link: one that went with what was lost and nobody
	saw is annulled (payments.create_payment_link) and asked for again. What it saved by itself (a commit) is still not
	done again. With no `turn`: nobody waits for the gateway's answer.

	its_rows: each go keeps only the rows it changes (only_its_rows).

	A message that went out (once) is why one that waited too long does have another go: "nothing was saved" would have it
	sent twice."""
	if fn is None:
		return lambda f: retry_lost_race(f, entry_only=entry_only, refusal=refusal, turn=turn,
		                                 asks_again=asks_again, its_rows=its_rows)

	@wraps(fn)
	def wrapper(*args, **kwargs):
		if frappe.flags.kamra_retrying or (entry_only and not _is_the_request(fn)):
			return fn(*args, **kwargs)
		says = refusal or (NOTHING_SAVED if entry_only else None)
		messages = len(frappe.local.message_log or [])
		frappe.flags.kamra_retrying, waited = True, False
		try:
			with several_goes() as goes:
				for attempt in range(1, ATTEMPTS + 1):
					frappe.flags.kamra_no_way_back, saved = False, []
					start(goes)
					try:
						if its_rows:
							only_its_rows()
						if turn:
							wait_turn(turn(*args, **kwargs))
						if entry_only:
							frappe.db.after_commit.add(no_way_back)
							frappe.db.after_commit.add(lambda saved=saved: saved.append(1))
							return _whole(fn, args, kwargs)
						return fn(*args, **kwargs)
					except LOST as e:
						sent = went_out(goes)
						too_long = isinstance(e, frappe.QueryTimeoutError)
						last = attempt == ATTEMPTS or (too_long and (waited or not sent))
						waited = waited or too_long
						stuck = bool(saved or (frappe.flags.kamra_no_way_back and not asks_again))
						frappe.db.rollback()
						if last or stuck:
							_keep_what_stays(goes)
						if stuck or (last and not says):
							raise
						del frappe.local.message_log[messages:]  # what the lost attempt had to say
						if last:
							frappe.throw(frappe._(goes.only if sent else says),
							             title=None if sent else frappe._("Try again"))
						time.sleep(random.uniform(0.02, 0.08) * attempt)
		finally:
			frappe.flags.kamra_retrying = False
	return wrapper


def _whole(fn, args, kwargs):
	"""What `fn` answers, sure that the transaction it ends with is the one it started: a savepoint goes with a transaction
	the database drops. One that committed or rolled back by itself knows what it keeps."""
	its_own = []
	frappe.db.savepoint("kamra_one_go")
	frappe.db.after_commit.add(lambda: its_own.append("commit"))
	frappe.db.after_rollback.add(lambda: its_own.append("rollback"))
	out = fn(*args, **kwargs)
	if not its_own:
		try:
			frappe.db.release_savepoint("kamra_one_go")
		except frappe.db.OperationalError as e:
			if e.args[0] != 1305:  # the savepoint does not exist
				raise
			raise frappe.QueryDeadlockError("part of it was lost on the way") from e
	return out


def _is_the_request(fn) -> bool:
	"""Whether the request called `fn` by name, or an app's own version of it (override_whitelisted_methods)."""
	cmd = (frappe.local.form_dict or {}).get("cmd") if getattr(frappe.local, "request", None) else None
	return bool(cmd) and str(cmd).rsplit(".", 1)[-1] == fn.__name__
