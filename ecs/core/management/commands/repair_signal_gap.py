"""Replay the signals that 2.5.2 sent to no receiver (incident 2026-11-27).

Between --since (2.5.2 deploy) and --until (2.5.3 deploy) the trigger modules
were not imported, so the study, vote and meeting receivers never ran. This
command rebuilds the events of that window from the database and sends each
signal again with its original arguments, oldest first, so the receivers do
what they would have done then (PDFs, task changes, scheduling, mails).

Without --apply it only lists the events. With --apply everything runs in one
transaction; system messages are queued in the database and sent after commit.
After each event it logs what changed. The output holds ids, workflow node
uids, counts and timestamps only: no names, titles, subjects or texts.
"""
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ecs.checklists.models import Checklist
from ecs.communication.models import Message
from ecs.core.models import Submission, SubmissionForm
from ecs.core.models.submissions import CTRSubmissionForm
from ecs.core.signals import (
    on_categorization, on_initial_review, on_study_change, on_study_submit,
)
from ecs.meetings.models import Participation, TimetableEntry
from ecs.tasks.models import Task
from ecs.users.utils import sudo
from ecs.votes.constants import PERMANENT_VOTE_RESULTS
from ecs.votes.models import Vote
from ecs.votes.signals import on_vote_publication
from ecs.workflow.signals import token_marked_deleted

# Order of events with the same timestamp: the submit view saves the form
# (post_save -> on_study_change) before it sends on_study_submit.
STUDY_CHANGE, STUDY_SUBMIT, INITIAL_REVIEW, CATEGORIZATION, VOTE, TASK_DELETED = range(6)


def _submission_tasks(uids):
    return Task.unfiltered.filter(
        content_type=ContentType.objects.get_for_model(Submission),
        task_type__workflow_node__uid__in=uids,
    ).select_related('task_type__workflow_node')


def _form_before(submission, at):
    """The newest form of the study created before `at` (InitialReview reviews newest_form)."""
    forms = (submission.ctr_forms if submission.uses_ctr_form else submission.forms)
    return forms(manager='unfiltered').filter(created_at__lte=at).order_by('-pk').first()


def _study_state(submission_id):
    """Ids of what the receivers may change on a study; compared before and after."""
    s = Submission.unfiltered.get(pk=submission_id)
    entries = TimetableEntry.objects.filter(submission_id=submission_id)
    return {
        'current form': s.current_submission_form_id,
        'current CTR form': s.current_ctr_form_id,
        'pending vote': s.current_pending_vote_id,
        'pending vote form': Vote.unfiltered.filter(pk=s.current_pending_vote_id).values_list(
            'submission_form_id', 'ctr_submission_form_id').first(),
        'published vote': s.current_published_vote_id,
        'lane': s.workflow_lane,
        'meetings': sorted(entries.values_list('meeting_id', flat=True)),
        'participations': Participation.objects.filter(entry__in=entries).count(),
    }


def _task_state(task_id):
    return {
        'participations on unstarted meetings': Participation.objects.filter(
            task_id=task_id, entry__meeting__started=None).count(),
    }


class Command(BaseCommand):
    help = "Replay the study/vote/task signals that had no receiver between --since and --until."

    def add_arguments(self, parser):
        parser.add_argument('--since', required=True, help='T0, ISO 8601 with zone, e.g. 2026-11-27T13:05:00Z')
        parser.add_argument('--until', required=True, help='T1, ISO 8601 with zone, e.g. 2026-11-30T16:22:01Z')
        parser.add_argument('--apply', action='store_true', help='send the signals (default: list them)')

    def handle(self, since, until, apply, **_options):
        t0, t1 = self._parse(since), self._parse(until)
        self.stdout.write(f'window {t0.isoformat()} .. {t1.isoformat()}, {"APPLY" if apply else "report only"}')
        events = sorted(self._events(t0, t1), key=lambda e: (e[0], e[1], e[2]))
        if not apply:
            for at, _kind, _pk, line, _state, _send in events:
                self.stdout.write(f'{at.isoformat()}  {line}')
            self.stdout.write(f'{len(events)} events. Report only; run with --apply to send the signals.')
            return

        totals = {}
        try:
            with transaction.atomic():
                for n, (at, _kind, _pk, line, state, send) in enumerate(events, 1):
                    self.stdout.write(f'[{n}/{len(events)}] {at.isoformat()}  {line}')
                    before = state()
                    started = timezone.now()
                    send()
                    for effect, count in self._effects(started, before, state()):
                        totals[effect] = totals.get(effect, 0) + count
        except Exception as e:
            self.stdout.write(self.style.ERROR(
                f'FAILED, rolled back, nothing was changed: {type(e).__name__}'))
            raise
        self.stdout.write(self.style.SUCCESS(f'Committed {len(events)} events.'))
        for effect, count in sorted(totals.items()):
            self.stdout.write(f'  total {effect}: {count}')

    def _effects(self, started, before, after):
        """Log what the last event changed; yield (effect, count) for the totals."""
        tasks = Task.unfiltered.select_related('task_type__workflow_node')
        changes = (
            ('tasks created', tasks.filter(created_at__gte=started)),
            ('tasks closed', tasks.filter(closed_at__gte=started)),
            ('tasks deleted', tasks.filter(deleted_at__gte=started)),
        )
        logged = False
        for effect, qs in changes:
            items = [f'{t.pk} {t.task_type.workflow_node.uid}' for t in qs.order_by('pk')]
            if items:
                self.stdout.write(f'    {effect}: {", ".join(items)}')
                logged = True
                yield effect, len(items)
        receivers = list(Message.objects.filter(timestamp__gte=started).order_by('pk')
                         .values_list('receiver_id', flat=True))
        if receivers:
            self.stdout.write(f'    messages queued: {len(receivers)} to users {receivers}')
            logged = True
            yield 'messages queued', len(receivers)
        for key in before:
            if before[key] != after[key]:
                self.stdout.write(f'    {key}: {before[key]} -> {after[key]}')
                logged = True
                yield f'changed {key}', 1
        if not logged:
            self.stdout.write('    no change')

    def _parse(self, value):
        dt = parse_datetime(value)
        if dt is None or dt.tzinfo is None:
            raise CommandError(f'{value!r} is not an ISO 8601 date-time with a zone')
        return dt

    def _events(self, t0, t1):
        """Yield (time, kind, pk, report line, state(), send())."""
        window = {'created_at__gte': t0, 'created_at__lt': t1}

        # Form saved: _post_submission_form_save / _post_ctr_submission_form_save.
        for model in (SubmissionForm, CTRSubmissionForm):
            for form in model.unfiltered.filter(is_transient=False, **window).select_related('submission'):
                old = model.unfiltered.filter(
                    submission=form.submission, is_transient=False, pk__lt=form.pk).order_by('-pk').first()
                yield (form.created_at, STUDY_CHANGE, form.pk,
                       f'study change    submission {form.submission_id} {model.__name__} {form.pk} '
                       f'{"resubmission of " + str(old.pk) if old else "first version"}',
                       lambda sid=form.submission_id: _study_state(sid),
                       self._study_change(form, old))

        # Submit view: every form it saved, notification updates (transient) included.
        forms = SubmissionForm.unfiltered.filter(**window).exclude(
            is_transient=True, is_notification_update=False).select_related('submission', 'presenter')
        for form in forms:
            yield (form.created_at, STUDY_SUBMIT, form.pk,
                   f'study submit    submission {form.submission_id} form {form.pk} user {form.presenter_id}, '
                   f'{"has PDF, render skipped" if form.pdf_document_id else "PDF render queued"}',
                   lambda sid=form.submission_id: _study_state(sid),
                   self._study_submit(form))

        closed = {'closed_at__gte': t0, 'closed_at__lt': t1, 'deleted_at': None}
        for task in _submission_tasks(('initial_review', 'initial_thesis_review')).filter(**closed):
            submission = Submission.unfiltered.get(pk=task.data_id)
            form = _form_before(submission, task.closed_at)
            yield (task.closed_at, INITIAL_REVIEW, task.pk,
                   f'initial review  submission {submission.pk} task {task.pk} form {form.pk} '
                   f'{"acknowledged" if form.is_acknowledged else "declined"}',
                   lambda sid=submission.pk: _study_state(sid),
                   self._initial_review(task, submission, form))

        for task in _submission_tasks(('categorization',)).filter(**closed):
            submission = Submission.unfiltered.get(pk=task.data_id)
            first = not _submission_tasks(('categorization',)).filter(
                data_id=submission.pk, deleted_at=None, closed_at__lt=task.closed_at).exists()
            yield (task.closed_at, CATEGORIZATION, task.pk,
                   f'categorization  submission {submission.pk} task {task.pk} '
                   f'{"first" if first else "again"}, lane {submission.workflow_lane}',
                   lambda sid=submission.pk: _study_state(sid),
                   self._categorization(task, submission))

        for vote in Vote.unfiltered.filter(published_at__gte=t0, published_at__lt=t1):
            line = f'vote published  submission {vote.submission_id} vote {vote.pk} result {vote.result}'
            if vote.result in PERMANENT_VOTE_RESULTS:
                checklist_tasks = Task.unfiltered.filter(
                    content_type=ContentType.objects.get_for_model(Checklist),
                    data_id__in=Checklist.unfiltered.filter(submission_id=vote.submission_id).values('id'),
                ).open().values_list('pk', flat=True)
                if checklist_tasks:
                    line += f', deletes open checklist tasks {list(checklist_tasks)}'
            yield (vote.published_at, VOTE, vote.pk, line,
                   lambda sid=vote.submission_id: _study_state(sid),
                   self._vote(vote))

        deleted = Task.unfiltered.filter(
            deleted_at__gte=t0, deleted_at__lt=t1, workflow_token__isnull=False,
        ).select_related('workflow_token', 'task_type__workflow_node')
        for task in deleted:
            yield (task.deleted_at, TASK_DELETED, task.pk,
                   f'task deleted    task {task.pk} {task.task_type.workflow_node.uid}',
                   lambda tid=task.pk: _task_state(tid),
                   self._task_deleted(task))

    # Each sender below mirrors its call site; the actor is the user whose
    # request sent the signal, since receivers read get_current_user().

    def _study_change(self, form, old):
        def send():
            submission = Submission.unfiltered.get(pk=form.submission_id)
            with sudo(form.presenter):
                on_study_change.send(Submission, submission=submission, old_form=old, new_form=form)
        return send

    def _study_submit(self, form):
        def send():
            # on_study_submit closes the submitter's open (b2_)resubmission
            # task. One created after this form (e.g. by a later declined
            # review) did not exist at submit time: hide it for the signal.
            later = list(_submission_tasks(('resubmission', 'b2_resubmission')).filter(
                data_id=form.submission_id, closed_at=None, deleted_at=None,
                created_at__gt=form.created_at).values_list('pk', flat=True))
            Task.unfiltered.filter(pk__in=later).update(closed_at=form.created_at)
            submission = Submission.unfiltered.get(pk=form.submission_id)
            with sudo(form.presenter):
                on_study_submit.send(Submission, submission=submission, form=form, user=form.presenter)
            Task.unfiltered.filter(pk__in=later).update(closed_at=None)
        return send

    def _initial_review(self, task, submission, form):
        def send():
            with sudo(task.assigned_to):
                on_initial_review.send(
                    Submission, submission=Submission.unfiltered.get(pk=submission.pk),
                    form=type(form).unfiltered.get(pk=form.pk))
        return send

    def _categorization(self, task, submission):
        def send():
            # Categorization.pre_perform sends the signal before the task is
            # closed, and on_categorization tells a first categorization by
            # "no categorization closed yet". Reopen this one and every later
            # one for the signal, then restore their closed_at.
            later = dict(_submission_tasks(('categorization',)).filter(
                data_id=submission.pk, closed_at__gte=task.closed_at).values_list('pk', 'closed_at'))
            Task.unfiltered.filter(pk__in=later).update(closed_at=None)
            with sudo(task.assigned_to):
                on_categorization.send(Submission, submission=Submission.unfiltered.get(pk=submission.pk))
            for pk, closed_at in later.items():
                Task.unfiltered.filter(pk=pk).update(closed_at=closed_at)
        return send

    def _vote(self, vote):
        def send():
            with sudo():
                on_vote_publication.send(sender=Vote, vote=Vote.unfiltered.get(pk=vote.pk))
        return send

    def _task_deleted(self, task):
        def send():
            with sudo():
                token_marked_deleted.send(task.workflow_token)
        return send
