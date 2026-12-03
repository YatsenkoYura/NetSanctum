"""A letter is a stranger's input, and syncing must not change the mailbox."""

import asyncio
import unittest
from email.message import EmailMessage
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.core.database import Base
from app.modules.mail import imap, router, services, tasks
from app.modules.mail.models import (
    MailAccount,
    MailAttachment,
    MailContact,
    MailDeletedMessage,
    MailFolder,
    MailMessage,
)
from app.modules.mail.sanitize import html_to_text, sanitize_html
from app.modules.mail.schemas import MessageCreate
from app.modules.mail.tests.test_mail import MailSession


class SanitizerTests(unittest.TestCase):
    def test_nothing_that_runs_survives(self):
        attacks = (
            "<svg/onload=alert(1)>",
            '<a href="javascript:alert(1)">x</a>',
            '<a href="jAvAsCrIpT&#58;alert(1)">x</a>',
            '<a href=" \tjava\nscript:alert(1)">x</a>',
            "<img/src=x/onerror=alert(1)>",
            '<img src="data:image/svg+xml;base64,PHN2Zz4=">',
            "<script>alert(1)</script>",
            "<scr<script></script>ipt>alert(1)</script>",
            '<p title="<img src=x onerror=alert(1)>">x</p>',
            "<iframe src=//evil></iframe><meta http-equiv=refresh content=0>",
            "<!--<img src=x onerror=alert(1)>-->",
            "<div onclick=alert(1) style=position:fixed>x</div>",
            "<math><mtext><img src=x onerror=alert(1)></mtext></math>",
        )
        for attack in attacks:
            with self.subTest(attack=attack):
                cleaned = sanitize_html(attack).lower()
                for forbidden in ("<script", "<svg", "<iframe", "<meta", "javascript:", " on", "style="):
                    self.assertNotIn(forbidden, cleaned)

    def test_ordinary_markup_and_own_pictures_stay(self):
        cleaned = sanitize_html(
            '<p>Hi <b>there</b></p><a href="https://example.com/?a=1&b=2">link</a>'
            '<img src="cid:image001.png@01D9" width="10"><img src="https://tracker.example/p.gif">'
        )
        self.assertIn("<p>Hi <b>there</b></p>", cleaned)
        self.assertIn('href="https://example.com/?a=1&amp;b=2"', cleaned)
        self.assertIn('rel="noopener noreferrer nofollow"', cleaned)
        self.assertIn('<img src="cid:image001.png@01D9" width="10">', cleaned)
        self.assertNotIn("tracker.example", cleaned)

    def test_a_letter_cannot_close_the_page_around_it(self):
        self.assertEqual("<div>a</div>b", sanitize_html("</div></div><div>a</div></main>b"))
        self.assertEqual("<b>a</b>", sanitize_html("<b>a"))

    def test_cleaning_twice_changes_nothing(self):
        once = sanitize_html("<p>1 &lt; 2 &amp; 3</p><br/>")
        self.assertEqual(once, sanitize_html(once))

    def test_preview_text_has_no_markup(self):
        self.assertEqual("Hi\nthere", html_to_text("<style>p{}</style><p>Hi</p><p>there</p>"))


class FakeMailbox:
    """The few IMAP calls the sync makes, remembering what was asked."""

    def __init__(self, letters, **special):
        # [(raw bytes, seen)], oldest first; extra folders are named after their mark.
        self.folders = {"INBOX": letters, **special}
        self.special = {name: name for name in special}
        self.letters = letters
        self.criteria: list[str] = []
        self.fetched: list[str] = []
        self.readonly = None

    def __call__(self, host, port, timeout=None):
        self.timeout = timeout
        return self

    def login(self, user, password):
        return "OK", []

    def list(self):
        return "OK", [b'(\\HasNoChildren) "." "INBOX"'] + [
            f'(\\HasNoChildren \\{mark}) "." "{name}"'.encode() for name, mark in self.special.items()
        ]

    def select(self, mailbox, readonly=False):
        self.readonly = readonly if self.readonly in (None, True) else self.readonly
        self.letters = self.folders[mailbox.strip('"')]
        return "OK", [b"1"]

    def search(self, charset, criteria):
        self.criteria.append(criteria)
        everything = criteria == "ALL" or criteria.startswith("SINCE")
        numbers = [str(n) for n, (_, seen) in enumerate(self.letters, 1) if everything or not seen]
        return "OK", [" ".join(numbers).encode()]

    def fetch(self, numbers, what):
        self.fetched.append(what)
        reply = []
        for number in numbers.split(","):
            raw, seen = self.letters[int(number) - 1]
            body = raw if what == "(BODY.PEEK[])" else raw.split(b"\n\n", 1)[0] + b"\n\n"
            # FLAGS after the literal, as some servers send them.
            reply += [(f"{number} (BODY[] {{{len(body)}}}".encode(), body)]
            reply += [b" FLAGS (\\Seen))" if seen else b" FLAGS ())"]
        return "OK", reply

    def logout(self):
        return "BYE", []


def letter(message_id, *, subject="s", references=None, in_reply_to=None, html=None):
    message = EmailMessage()
    message["From"] = "Ann <ann@example.com>"
    message["To"] = "list@example.org"
    message["Subject"] = subject
    if message_id:
        message["Message-ID"] = message_id
    if references:
        message["References"] = references
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
    message.set_content(html or "body", subtype="html" if html else "plain")
    return message.as_bytes()


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://")
        event.listen(self.engine, "connect", lambda c, _: c.execute("PRAGMA foreign_keys=ON"))
        tables = (MailFolder, MailAccount, MailMessage, MailContact, MailAttachment, MailDeletedMessage)
        Base.metadata.create_all(self.engine, tables=[model.__table__ for model in tables])
        self.session = Session(self.engine, expire_on_commit=False)
        self.db = MailSession(self.session)
        self.db.flush = self._flush
        self.account = MailAccount(
            user_id=1,
            email_address="me@example.com",
            imap_host="imap.test",
            imap_port=993,
            imap_username="me",
            imap_password="x",
            smtp_host="smtp.test",
            smtp_port=587,
            smtp_username="me",
            smtp_password="x",
        )
        self.session.add(self.account)
        self.session.commit()

    async def _flush(self):
        self.session.flush()

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def sync(self, mailbox, **options):
        with (
            patch("imaplib.IMAP4_SSL", mailbox),
            patch.object(services, "_decrypt_account_passwords", return_value=("p", "p")),
        ):
            return asyncio.run(services.sync_account(self.db, 1, self.account, **options))

    def messages(self):
        return asyncio.run(services.list_messages(self.db, 1, account=self.account))

    def test_the_mailbox_is_only_looked_at(self):
        mailbox = FakeMailbox([(letter("<1@x>"), False)])
        self.sync(mailbox)

        self.assertTrue(mailbox.readonly)
        self.assertEqual(imap.TIMEOUT_SECONDS, mailbox.timeout)
        for what in mailbox.fetched:
            self.assertIn("BODY.PEEK[", what)
            self.assertNotIn("RFC822", what)

    def test_repeating_the_sync_reaches_older_unread_letters(self):
        mailbox = FakeMailbox([(letter(f"<{n}@x>", subject=str(n)), False) for n in range(5)])

        created = [self.sync(mailbox, limit=2)["created"] for _ in range(4)]

        self.assertEqual([2, 2, 1, 0], created)
        self.assertEqual(5, len(self.messages()))

    def test_letters_without_a_message_id_are_not_stored_twice(self):
        mailbox = FakeMailbox([(letter(None), False)])
        self.sync(mailbox)

        self.assertEqual(0, self.sync(mailbox)["created"])
        self.assertEqual(1, len(self.messages()))

    def test_special_folders_arrive_in_their_local_places(self):
        self.sync(
            FakeMailbox(
                [(letter("<in@x>"), False)],
                Sent=[(letter("<out@x>"), True)],
                Junk=[(letter("<junk@x>"), False)],
            )
        )

        folders = {m.id: m for m in self.messages()}
        names = {f.id: f.name for f in self.session.query(MailFolder)}
        self.assertEqual(
            {"<in@x>": "inbox", "<out@x>": "sent", "<junk@x>": "spam"},
            {m.message_id: names[m.folder_id] for m in folders.values()},
        )
        self.assertTrue(next(m for m in folders.values() if m.message_id == "<out@x>").is_read)

    def test_a_letter_in_two_folders_is_stored_once(self):
        same = (letter("<1@x>"), True)

        self.assertEqual(1, self.sync(FakeMailbox([same], Archive=[same]), sync_mode="all")["created"])

    def test_a_later_sync_asks_for_what_arrived_since(self):
        self.sync(FakeMailbox([(letter("<1@x>"), False)]))
        mailbox = FakeMailbox([(letter("<1@x>"), False)])
        self.sync(mailbox)

        self.assertRegex(mailbox.criteria[0], r"^OR UNSEEN SINCE \d\d-[A-Z][a-z]{2}-\d{4}$")

    def test_a_letter_read_elsewhere_becomes_read_here(self):
        self.sync(FakeMailbox([(letter("<1@x>"), False)]))
        self.sync(FakeMailbox([(letter("<1@x>"), True)]), sync_mode="all")
        self.session.expire_all()

        self.assertEqual([True], [m.is_read for m in self.messages()])

    def test_read_state_comes_from_the_server(self):
        self.sync(FakeMailbox([(letter("<1@x>"), True), (letter("<2@x>"), False)]), sync_mode="all")

        self.assertEqual({"<1@x>": True, "<2@x>": False}, {m.message_id: m.is_read for m in self.messages()})

    def test_a_deleted_letter_stays_deleted(self):
        mailbox = FakeMailbox([(letter("<1@x>"), False)])
        self.sync(mailbox)
        asyncio.run(services.delete_message(self.db, self.messages()[0]))

        self.assertEqual(0, self.sync(mailbox)["created"])
        self.assertEqual([], self.messages())

    def test_a_letter_not_addressed_to_us_by_name_shows_in_its_mailbox(self):
        self.sync(FakeMailbox([(letter("<1@x>"), False)]))

        self.assertEqual(["<1@x>"], [m.message_id for m in self.messages()])

    def test_replies_join_their_conversation_in_any_order(self):
        self.sync(
            FakeMailbox(
                [
                    (letter("<c@x>", references="<a@x> <b@x>", in_reply_to="<b@x>"), False),
                    (letter("<a@x>"), False),
                    (letter("<b@x>", in_reply_to="<a@x>"), False),
                    (letter("<other@x>"), False),
                ]
            )
        )
        threads = {m.message_id: m.thread_id for m in self.messages()}

        self.assertEqual(1, len({threads["<a@x>"], threads["<b@x>"], threads["<c@x>"]}))
        self.assertNotEqual(threads["<a@x>"], threads["<other@x>"])

    def test_an_html_letter_has_a_readable_preview(self):
        self.sync(FakeMailbox([(letter("<1@x>", html="<p>Hello <b>you</b></p>"), False)]))

        self.assertEqual("Hello you", self.messages()[0].body_text)

    def test_a_reconnected_mailbox_gets_its_letters_again(self):
        mailbox = [(letter("<1@x>"), False)]
        self.sync(FakeMailbox(list(mailbox)))
        sent = asyncio.run(services.get_or_create_folder(self.db, 1, "sent", is_system=True))
        self.session.add(
            MailMessage(user_id=1, account_id=self.account.id, folder_id=sent.id, subject="mine")
        )
        self.session.commit()

        asyncio.run(services.delete_account(self.db, self.account))
        self.session.expire_all()

        self.assertEqual(["mine"], [m.subject for m in self.session.query(MailMessage)])

    def test_deleting_a_folder_keeps_its_letters(self):
        folder = MailFolder(user_id=1, name="keep", is_system=False)
        self.session.add(folder)
        self.session.commit()
        self.session.add(MailMessage(user_id=1, folder_id=folder.id, subject="stay"))
        self.session.commit()

        self.assertTrue(asyncio.run(services.delete_folder(self.db, 1, folder.id)))

        self.session.expire_all()
        self.assertEqual(
            [("stay", None)], [(m.subject, m.folder_id) for m in self.session.query(MailMessage)]
        )

    def test_a_letter_that_did_not_leave_is_not_filed_as_sent(self):
        payload = MessageCreate(to=["a@example.com"], subject="s", body_text="b")
        failing = AsyncMock(side_effect=OSError("no route"))

        with patch.object(services, "send_email", failing), self.assertRaises(HTTPException) as raised:
            asyncio.run(
                router.api_create_message(
                    payload, account_id=None, user=type("U", (), {"id": 1})(), db=self.db
                )
            )

        self.assertEqual(502, raised.exception.status_code)
        self.assertEqual(0, self.session.query(MailMessage).count())


class FolderListingTests(unittest.TestCase):
    def test_marks_win_over_names(self):
        listing = [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren \\Sent) "/" "[Gmail]/&BB4-"',
            b'(\\HasNoChildren) "/" "Sent"',
            b"(\\HasNoChildren) NIL Spam",
        ]

        self.assertEqual({"sent": '"[Gmail]/&BB4-"', "spam": "Spam"}, imap.special_folders(listing))


class BackgroundSyncTests(unittest.TestCase):
    def run_pass(self, *, window_free=True, results=()):
        redis = MagicMock()
        redis.set.side_effect = lambda key, *a, **kw: window_free if key == tasks.PASS_KEY else True
        with (
            patch.object(tasks, "sync_redis_client", return_value=redis),
            patch.object(tasks, "SyncSessionLocal") as session,
            patch.object(tasks, "_sync", MagicMock(return_value=None)),
            patch.object(tasks, "run_async", side_effect=list(results)) as run,
            patch.object(tasks.sync_all_accounts, "apply_async") as again,
        ):
            scalars = session.return_value.__enter__.return_value.execute.return_value.scalars
            scalars.return_value = range(1, len(results) + 1)
            tasks.sync_all_accounts()
        return redis, run, again

    def test_one_dead_server_does_not_stop_the_others_or_the_loop(self):
        redis, run, again = self.run_pass(results=[OSError("down"), {"created": 2}])

        self.assertEqual(2, run.call_count)
        self.assertEqual(
            [tasks.lock_key(1), tasks.lock_key(2)], [call.args[0] for call in redis.delete.call_args_list]
        )
        again.assert_called_once_with(countdown=tasks.PERIOD_SECONDS)

    def test_a_second_loop_ends_instead_of_rearming(self):
        _, run, again = self.run_pass(window_free=False, results=[{"created": 1}])

        run.assert_not_called()
        again.assert_not_called()


class AttachmentTests(unittest.TestCase):
    def test_the_name_is_the_name(self):
        message = EmailMessage()
        message.set_content("hi")
        message.add_attachment(b"x", maintype="application", subtype="pdf", filename="отчёт.pdf")

        self.assertEqual(["отчёт.pdf"], [a["filename"] for a in services._extract_body(message).attachments])

    def test_only_pictures_open_in_the_browser(self):
        for content_type, disposition in (
            ("image/png", "inline"),
            ("image/svg+xml", "attachment"),
            ("text/html", "attachment"),
        ):
            attachment = MailAttachment(filename='отчёт ".x', content_type=content_type, data=b"x")
            with (
                self.subTest(content_type=content_type),
                patch.object(services, "get_attachment", AsyncMock(return_value=attachment)),
            ):
                response = asyncio.run(
                    router.api_preview_attachment(1, user=type("U", (), {"id": 1})(), db=None)
                )
                header = response.headers["content-disposition"]
                self.assertTrue(header.startswith(f"{disposition}; filename*=UTF-8''"), header)
                self.assertIn("sandbox", response.headers["content-security-policy"])


class OutgoingTests(unittest.TestCase):
    def test_headers_keep_the_address_and_thread_the_reply(self):
        sent = []

        class Server:
            def __init__(self, *args, **kwargs):
                pass

            def ehlo(self):
                pass

            def send_message(self, message):
                sent.append(message)

            def quit(self):
                pass

        with patch("smtplib.SMTP", Server):
            services._send_via_smtp(
                MessageCreate(to=["Боб <bob@example.com>"], subject="s", body_text="b", in_reply_to="<a@x>"),
                host="h",
                port=25,
                username="",
                password="",
                use_tls=False,
                from_email="me@example.com",
                from_name="Юрий",
                message_id="<new@example.com>",
            )

        message = sent[0]
        self.assertTrue(str(message["From"]).endswith("<me@example.com>"))
        self.assertTrue(str(message["To"]).endswith("<bob@example.com>"))
        self.assertEqual("<a@x>", message["In-Reply-To"])
        self.assertEqual("<new@example.com>", message["Message-ID"])


if __name__ == "__main__":
    unittest.main()
