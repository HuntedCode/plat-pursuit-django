"""Everything the guestbook keeps, in one migration: it is all there or none of it is.

THE LOCK. Adding a link to the accounts table waits for writes in progress there, and holds up new ones while it waits. So it gives up after
five seconds: the deploy stops with nothing changed, and can be run again. Both tables are empty, so the work itself takes no time.
"""
import django.core.validators
import django.db.models.deletion
import django.utils.timezone
import uuid
from django.conf import settings
from django.db import migrations, models


#: An earlier draft of this app had other migrations under other names. Where one was ever applied, stop before anything is touched: see
#: "If an earlier draft was ever installed" in docs/features/anniversary-guestbook.md.
REFUSE_A_DRAFT = """
SET LOCAL lock_timeout = '5s';
DO $$ BEGIN
    IF to_regclass('guestbook_signature') IS NOT NULL OR to_regclass('guestbook_guestbooksettings') IS NOT NULL
       OR to_regproc('guestbook_identity_changed') IS NOT NULL OR to_regproc('guestbook_account_deleted') IS NOT NULL THEN
        RAISE EXCEPTION 'An earlier draft of the guestbook is installed here. Nothing was changed. See docs/features/anniversary-guestbook.md.';
    END IF;
END $$;
"""
#: The database erases what belongs to an account as the account goes, whatever code deletes it. Not Django's own links, which
#: would leave it to whichever version of the site is running. Previews first: the database follows the links in this order, and
#: everything else that holds both takes them in it too.
ERASE_WITH_THE_ACCOUNT = """
SET LOCAL lock_timeout = '5s';
ALTER TABLE guestbook_openpreview ADD CONSTRAINT guestbook_preview_goes_with_account
    FOREIGN KEY (user_id) REFERENCES users_customuser (id) ON DELETE CASCADE;
ALTER TABLE guestbook_signature ADD CONSTRAINT guestbook_signature_goes_with_account
    FOREIGN KEY (user_id) REFERENCES users_customuser (id) ON DELETE CASCADE;
ALTER TABLE guestbook_signaturereport ADD CONSTRAINT guestbook_report_goes_with_account
    FOREIGN KEY (reporter_id) REFERENCES users_customuser (id) ON DELETE CASCADE;
ALTER TABLE guestbook_signaturereport ADD CONSTRAINT guestbook_report_goes_with_signature
    FOREIGN KEY (signature_id) REFERENCES guestbook_signature (id) ON DELETE CASCADE;
"""
LET_GO = """
SET LOCAL lock_timeout = '5s';
ALTER TABLE guestbook_signaturereport DROP CONSTRAINT guestbook_report_goes_with_signature, DROP CONSTRAINT guestbook_report_goes_with_account;
ALTER TABLE guestbook_openpreview DROP CONSTRAINT guestbook_preview_goes_with_account;
ALTER TABLE guestbook_signature DROP CONSTRAINT guestbook_signature_goes_with_account;
"""


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunSQL(REFUSE_A_DRAFT, migrations.RunSQL.noop),
        migrations.CreateModel(
            name="GuestbookSettings",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "accepting",
                    models.BooleanField(
                        default=False,
                        help_text="Members can sign released entries, until the day signing closes. Off: nobody can sign. Withdrawing and reporting still work.",
                        verbose_name="accepting signatures",
                    ),
                ),
                (
                    "showing",
                    models.BooleanField(
                        default=False,
                        help_text="Approved signatures are public on their entries. Off: none are, whatever was approved.",
                        verbose_name="showing signatures",
                    ),
                ),
                (
                    "recovered_at",
                    models.DateTimeField(
                        blank=True,
                        editable=False,
                        help_text="Set by recover_guestbook after the database was restored. Signatures agreed to before this are hidden until their writers agree again.",
                        null=True,
                        verbose_name="last recovered",
                    ),
                ),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "verbose_name": "guestbook switches",
                "verbose_name_plural": "guestbook switches",
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("pk", 1)),
                        name="guestbook_one_row_of_switches",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="Signature",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "position",
                    models.PositiveSmallIntegerField(
                        choices=[
                            (0, "Opening and campaign settings"),
                            (1, "Trophy 1"),
                            (2, "Trophy 2"),
                            (3, "Trophy 3"),
                            (4, "Trophy 4"),
                            (5, "Trophy 5"),
                            (6, "Trophy 6"),
                            (7, "Trophy 7"),
                            (8, "Platinum"),
                        ],
                        verbose_name="entry",
                    ),
                ),
                (
                    "attempt",
                    models.PositiveSmallIntegerField(
                        validators=[django.core.validators.MaxValueValidator(2)]
                    ),
                ),
                (
                    "text",
                    models.CharField(
                        blank=True,
                        help_text="Erased when declined, taken down or withdrawn.",
                        max_length=160,
                        verbose_name="answer",
                    ),
                ),
                (
                    "shown_as",
                    models.CharField(
                        blank=True,
                        help_text="As it was on the day. Erased with the answer.",
                        max_length=16,
                        verbose_name="PSN ID",
                    ),
                ),
                (
                    "signed_on",
                    models.DateField(
                        blank=True,
                        help_text="The day in US Eastern, as agreed to. Erased with the answer.",
                        null=True,
                        verbose_name="signed",
                    ),
                ),
                (
                    "question",
                    models.CharField(
                        help_text="As it was when answered.", max_length=240
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Waiting for review"),
                            ("approved", "Approved"),
                            ("declined", "Declined"),
                            ("withdrawn", "Withdrawn by the member"),
                            ("removed", "Taken down"),
                        ],
                        default="pending",
                        max_length=9,
                    ),
                ),
                (
                    "consent_version",
                    models.PositiveSmallIntegerField(
                        help_text="Which wording of the agreement was accepted."
                    ),
                ),
                (
                    "consented_at",
                    models.DateTimeField(
                        blank=True,
                        help_text="The last time. Later than the day signed only after a recovery. Erased with the answer.",
                        null=True,
                        verbose_name="agreed",
                    ),
                ),
                (
                    "decided_at",
                    models.DateTimeField(
                        blank=True, null=True, verbose_name="closed or approved"
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.DO_NOTHING,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ["-pk"],
            },
        ),
        migrations.CreateModel(
            name="SignatureReport",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "reason",
                    models.CharField(
                        choices=[
                            ("abuse", "Abusive or hateful"),
                            ("private", "Gives away private information"),
                            ("spoiler", "Spoils a game"),
                            ("spam", "Spam or a scam"),
                            ("other", "Something else"),
                        ],
                        max_length=8,
                    ),
                ),
                ("details", models.CharField(blank=True, max_length=300)),
                (
                    "created_at",
                    models.DateTimeField(
                        default=django.utils.timezone.now, verbose_name="sent"
                    ),
                ),
                (
                    "handled_at",
                    models.DateTimeField(
                        blank=True, null=True, verbose_name="dealt with"
                    ),
                ),
                (
                    "reporter",
                    models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.DO_NOTHING,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "signature",
                    models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.DO_NOTHING,
                        related_name="reports",
                        to="guestbook.signature",
                    ),
                ),
            ],
            options={
                "ordering": ["-pk"],
            },
        ),
        migrations.CreateModel(
            name="OpenPreview",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "position",
                    models.PositiveSmallIntegerField(
                        choices=[
                            (0, "Opening and campaign settings"),
                            (1, "Trophy 1"),
                            (2, "Trophy 2"),
                            (3, "Trophy 3"),
                            (4, "Trophy 4"),
                            (5, "Trophy 5"),
                            (6, "Trophy 6"),
                            (7, "Trophy 7"),
                            (8, "Platinum"),
                        ],
                        verbose_name="entry",
                    ),
                ),
                ("serial", models.UUIDField(default=uuid.uuid4)),
                (
                    "user",
                    models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.DO_NOTHING,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("user", "position"), name="guestbook_one_open_preview"
                    )
                ],
            },
        ),
        migrations.AddIndex(
            model_name="signature",
            index=models.Index(
                fields=["position", "status", "-id"], name="guestbook_by_entry"
            ),
        ),
        migrations.AddConstraint(
            model_name="signature",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status__in", ["pending", "approved"])),
                fields=("user", "position"),
                name="guestbook_one_live_signature",
            ),
        ),
        migrations.AddConstraint(
            model_name="signature",
            constraint=models.UniqueConstraint(
                fields=("user", "position", "attempt"),
                name="guestbook_each_attempt_once",
            ),
        ),
        migrations.AddConstraint(
            model_name="signature",
            constraint=models.CheckConstraint(
                condition=models.Q(("attempt__gte", 1), ("attempt__lte", 2)),
                name="guestbook_attempts_in_range",
            ),
        ),
        migrations.AddConstraint(
            model_name="signature",
            constraint=models.CheckConstraint(
                condition=models.Q(("position__lte", 8)),
                name="guestbook_position_in_range",
            ),
        ),
        migrations.AddConstraint(
            model_name="signature",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("consented_at__isnull", False),
                        ("signed_on__isnull", False),
                        ("status__in", ["pending", "approved"]),
                        models.Q(("text", ""), _negated=True),
                        models.Q(("shown_as", ""), _negated=True),
                    ),
                    models.Q(
                        models.Q(
                            ("status__in", ["pending", "approved"]), _negated=True
                        ),
                        ("consented_at", None),
                        ("shown_as", ""),
                        ("signed_on", None),
                        ("text", ""),
                    ),
                    _connector="OR",
                ),
                name="guestbook_closed_text_is_erased",
            ),
        ),
        migrations.AddConstraint(
            model_name="signaturereport",
            constraint=models.UniqueConstraint(
                fields=("signature", "reporter"), name="guestbook_one_report_each"
            ),
        ),
        migrations.RunSQL(ERASE_WITH_THE_ACCOUNT, LET_GO),
    ]
