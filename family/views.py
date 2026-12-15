import datetime as dt
import itertools
from typing import Any

from django import forms
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, QuerySet
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.text import slugify
from django.views import View
from django.views.generic import CreateView, DeleteView, DetailView, ListView, TemplateView, UpdateView
from hdate import HebrewDate
from hdate.hebrew_date import Months
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from family.access import (
    PersonVisibility,
    can_see_birth_year,
    person_is_visible,
    person_is_visible_to,
    visible_people_for_tree,
    visible_people_queryset,
)
from family.branches import branch_color, compute_branches, compute_family_numbers
from family.forms import PersonForm, UnionEditForm, UnionForm
from family.hebrew import gregorian_to_hebrew, hebrew_to_gregorian
from family.history import person_history
from family.kvitel import KvitelLine, build_kvitel, has_living_spouse_or_children
from family.models import Person, Union
from family.suggestions import SuggestionApplyMixin
from family.tree_chart import build_chart_data
from notifications.audience import PreferenceResolver, available_channels
from notifications.helpers import channel_rows
from notifications.models import EventType, Occurrence
from notifications.tasks import (
    person_event_type_applies,
    person_has_passed_coming_of_age,
    union_is_eligible_for_notifications,
)
from tenants.mixins import (
    FamilyEditorRequiredMixin,
    FamilyOwnerRequiredMixin,
    FamilyRequiredMixin,
    FamilyScopedMixin,
)
from tenants.models import Family, FamilyMembership


class HelpView(LoginRequiredMixin, TemplateView):
    """Reference documentation, not an onboarding flow.

    Reachable any time from the nav, not shown automatically on first
    login. Login-required only (not FamilyRequiredMixin), since it needs
    to be usable before someone has created or joined their first family -
    exactly when the "everyone" section matters most. The owner/editor
    section is gated the same way every other role-specific block in this
    app is (request.family_role is None, not an error, when there's no
    current family - see CurrentFamilyMiddleware).
    """

    template_name = "family/help.html"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        if self.request.family is not None:
            context["family_owners"] = _family_owner_contacts(self.request.family)
            context["tree_url"] = _tree_url(self.request)
        return context


def _tree_url(request: HttpRequest) -> str | None:
    """Where this page's own several "view the tree" mentions should link - computed once, not per mention.

    The viewer's own tree if they have one, else the family's tree root's
    (still a real tree to look at, just not centered on them), else None -
    there's no generic, person-less tree view to fall back to (unlike
    family:home, a redirect target, this always needs a real URL to embed
    directly in a link).
    """
    person = request.self_person or request.family.tree_root
    if person is None:
        return None
    return reverse("family:family_tree", args=[person.uuid])


def _family_owner_contacts(family: Family) -> list[dict[str, str | None]]:
    """Who to contact about a workspace: its owner(s), by name and email.

    Email only, never phone - a member reaching out about a family/tenant
    problem (a role that needs changing, a record only an owner can
    delete) is exactly the kind of contact that shouldn't assume SMS is
    even set up. Named via the owner's own Person record in this family
    when one exists (the name people actually recognize them by), falling
    back to their account email when it doesn't (e.g. an owner who hasn't
    been added to their own family's tree).
    """
    memberships = (
        FamilyMembership.objects.filter(family=family, role=FamilyMembership.Role.OWNER)
        .select_related("account")
        .order_by("account__email")
    )
    contacts = []
    for membership in memberships:
        account = membership.account
        person = family.people.filter(account=account).first()
        contacts.append(
            {
                "name": person.display_name if person else (account.email or "Owner"),
                "email": account.email,
            }
        )
    return contacts


class GregorianToHebrewView(LoginRequiredMixin, View):
    """AJAX-only: converts a Gregorian date to its Hebrew equivalent.

    Lets a create/edit form's Hebrew year/month/day fields be *prefilled*
    as a convenience while someone's filling in the Gregorian date next to
    them. Login-required only, like HelpView - this is pure calendar
    math, not family data, so it doesn't need FamilyRequiredMixin.

    This is deliberately just a prefill, never authoritative - see
    AGENTS.md's "two calendars are recorded independently, never
    derived" rule. The conversion is ambiguous whenever the actual event
    happened after sunset (the Hebrew date has already advanced by then),
    which only whoever's entering the data can judge - the frontend
    (person_form.html/union_form.html via hebrew_autofill.js) only ever
    calls this when the Hebrew fields are still empty, so it can never
    clobber a value someone already typed in, and always leaves the
    result editable rather than locking it in.
    """

    http_method_names = ["post"]

    def post(self, request: HttpRequest) -> JsonResponse:
        raw_date = request.POST.get("date")
        try:
            gregorian_date = dt.date.fromisoformat(raw_date)
        except (TypeError, ValueError):
            return JsonResponse({"error": "Invalid or missing date."}, status=400)

        hebrew_date = gregorian_to_hebrew(gregorian_date)
        return JsonResponse(
            {
                "year": hebrew_date.year,
                "month": hebrew_date.month.value,
                "day": hebrew_date.day,
            }
        )


class HebrewToGregorianView(LoginRequiredMixin, View):
    """AJAX-only: converts a Hebrew date to its Gregorian equivalent.

    The read half of the Hebrew/Gregorian mismatch warning
    (hebrew_mismatch_warning.js) - GregorianToHebrewView above is the
    write half (prefilling empty Hebrew fields). This view never writes
    back into either date field; the JS only uses the returned date to
    compare against whatever Gregorian date is already entered, and warn
    if they're off by more than the one day sunset can plausibly explain
    - see that file's own docstring. Login-required only, same reasoning
    as GregorianToHebrewView: pure calendar math, not family data.
    """

    http_method_names = ["post"]

    def post(self, request: HttpRequest) -> JsonResponse:
        # Both the HebrewDate construction and the actual conversion can
        # raise ValueError - constructing one only validates that
        # year/month/day are individually sensible (e.g. a real month
        # for that year), not that the resulting date is convertible to
        # a real Gregorian one at all. Found for real via Sentry: a
        # year far outside any plausible lifetime (a typo, or a still-
        # mid-edit value read too early - see hebrew_mismatch_warning.js)
        # constructs a perfectly valid HebrewDate, but hdate's own
        # to_gdate() then underflows Python's date.fromordinal and
        # raises "ordinal must be >= 1" - a real crash for what's
        # supposed to be a purely assistive, never-authoritative check
        # (see this view's own docstring).
        try:
            hebrew_date = HebrewDate(
                int(request.POST.get("year")),
                Months(int(request.POST.get("month"))),
                int(request.POST.get("day")),
            )
            gregorian_date = hebrew_to_gregorian(hebrew_date)
        except (TypeError, ValueError):
            return JsonResponse({"error": "Invalid or missing Hebrew date."}, status=400)

        return JsonResponse({"date": gregorian_date.isoformat()})


class HomeView(FamilyRequiredMixin, View):
    """Landing page at `/` - the account's own person in their family tree, or Upcoming as a fallback.

    FamilyRequiredMixin's own dispatch() already guarantees request.family
    is resolved (real login, unambiguous family - redirecting to the
    switcher/onboarding otherwise) by the time get() runs, so
    request.self_person (tenants.middleware.CurrentFamilyMiddleware) is
    trustworthy here. accounts.views.VerifyMagicLinkView redirects here
    rather than resolving this itself, deliberately: right after that
    view's own login() call, request.family/request.self_person for
    that same request are still the *pre-login* values (middleware ran
    before the view, off of whatever request.user was at the start of
    the request) - redirecting here instead means the actual resolution
    happens on a fresh follow-up request, once the browser's sent the
    now-authenticated session back and middleware has run again for
    real, sidestepping that staleness rather than working around it.
    """

    def get(self, request: HttpRequest) -> HttpResponse:
        if request.self_person is not None:
            return redirect("family:family_tree", uuid=request.self_person.uuid)
        return redirect("family:dashboard")


class DashboardView(FamilyRequiredMixin, TemplateView):
    template_name = "family/dashboard.html"

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        request = self.request

        # Everyone in the family is notified about everything by default,
        # so "upcoming" is just this family's occurrences, minus whatever
        # this account has muted. Pull a generous batch before trimming to
        # 20, since the mute check happens in Python per row.
        # Ordered explicitly by (occurrence_date, send_date, event_type
        # name) rather than relying on Occurrence.Meta's own default
        # ordering - occurrence_date, the real date the event falls on,
        # is what's actually displayed (see dashboard.html), so it has
        # to be the primary sort key too, not send_date. Wedding's own
        # notify_days_before=3 makes this a real, not just theoretical,
        # divergence: its send_date always lands ~3 days before its
        # occurrence_date, so sorting by send_date alone could show a
        # Wedding "3 days from now" ahead of a Birthday "tomorrow" in
        # the list, reading as out of chronological order even though
        # the dates shown are correct on their own. The third key keeps
        # multiple event types sharing a timeline point (below) in a
        # stable, predictable order instead of whatever incidental order
        # the DB happens to return them in.
        # send_date__gte=today OR is_sent=False, not send_date__gte alone -
        # matches send_due_notifications' own self-healing philosophy
        # (send_date can legitimately land in the past: a missed run, or a
        # same-day Shabbos/Yom Tov shift). An occurrence stuck unsent with a
        # past send_date is still real and about to send - it shouldn't
        # silently vanish from "Upcoming".
        candidates = list(
            Occurrence.objects.filter(models.Q(send_date__gte=timezone.localdate()) | models.Q(is_sent=False))
            .filter(
                models.Q(person__family=request.family)
                | models.Q(union__person_a__family=request.family)
                | models.Q(union__person_b__family=request.family)
            )
            .select_related(
                "person__family", "union__person_a__family", "union__person_b__family", "event_type"
            )
            .order_by("occurrence_date", "send_date", "event_type__name")[:100]
        )

        # One preference/immediate-family batch load for this account across
        # every candidate below, instead of channels_for_account's own 2-4
        # queries repeated per candidate (up to 100 of them) - see
        # notifications.audience.PreferenceResolver and AGENTS.md's note on
        # this page's query cost. Scoped to whichever families actually show
        # up among the candidates already fetched above (a union can pull in
        # an in-law's other family), not just request.family.
        family_ids = set()
        for occurrence in candidates:
            if occurrence.person is not None:
                family_ids.add(occurrence.person.family_id)
            else:
                family_ids.add(occurrence.union.person_a.family_id)
                family_ids.add(occurrence.union.person_b.family_id)
        resolver = PreferenceResolver(account_ids=[request.user.id], family_ids=family_ids)
        resolver.preload_sibling_lines(
            occurrence.person
            for occurrence in candidates
            if occurrence.person is not None and occurrence.event_type.code == EventType.BuiltinCode.YAHRZEIT
        )

        upcoming = []
        for occurrence in candidates:
            # Matches notifications.models.Message.family's own
            # resolution - person.family, or union.person_a.family for a
            # union-anchored occurrence, not necessarily request.family.
            sending_family = (
                occurrence.person.family
                if occurrence.person is not None
                else occurrence.union.person_a.family
            )
            if resolver.channels_for_account(
                request.user,
                occurrence.event_type,
                family=sending_family,
                person=occurrence.person,
                union=occurrence.union,
            ):
                upcoming.append(occurrence)
            if len(upcoming) >= 20:
                break

        # Grouped by (send_date, occurrence_date) - not occurrence_date
        # alone - for the timeline's one-point-per-date display: two
        # different people's occurrences can share an occurrence_date
        # without sharing a send_date (Wedding's own notify_days_before=3
        # vs. every other type's 0, for one), and grouping on
        # occurrence_date alone would lump a "coming up" Wedding in with
        # an "is today" Birthday landing on the very date it's about.
        # Safe to group adjacent-only (itertools.groupby, not a
        # sort+group) - the queryset above is already ordered by
        # (occurrence_date, send_date, ...), so rows sharing both are
        # already contiguous regardless of the order the two are named in
        # this key tuple.
        context["upcoming_groups"] = [
            {"send_date": send_date, "occurrence_date": occurrence_date, "occurrences": list(group)}
            for (send_date, occurrence_date), group in itertools.groupby(
                upcoming, key=lambda occurrence: (occurrence.send_date, occurrence.occurrence_date)
            )
        ]
        return context


def _filtered_people_queryset(request: HttpRequest) -> QuerySet[Person]:
    """The family/show_untracked/name-search filtering shared by PersonListView and PersonExportView.

    Doesn't apply Person.visibility - PersonListView layers that on top
    for a non-editor viewer; PersonExportView never needs to, since it's
    owner/editor only (FamilyEditorRequiredMixin), and owners/editors
    always see everyone regardless of visibility.
    """
    people = Person.objects.filter(family=request.family)
    if not (request.family_permissions.can_edit and request.GET.get("show_untracked")):
        people = people.filter(notifications_enabled=True)
    query = request.GET.get("q", "").strip()
    if query:
        people = people.filter(
            models.Q(first_name_en__icontains=query)
            | models.Q(last_name_en__icontains=query)
            | models.Q(nickname__icontains=query)
            | models.Q(first_name_he__icontains=query)
            | models.Q(last_name_he__icontains=query)
        )
    return people


class PersonListView(FamilyRequiredMixin, ListView):
    """Lists this family's people, hiding lineage-only stubs by default.

    Lineage-only stubs (notifications_enabled=False - see
    Person.notifications_enabled) are hidden by default: they're
    ancestors recorded for the tree, not people anyone's looking someone
    up by name to find. An editor/owner can still reveal them here via
    ?show_untracked=1 - everyone else can still reach one through the
    tree or a tracked relation's profile, neither of which filters on
    this.
    """

    model = Person
    template_name = "family/person_list.html"
    context_object_name = "people"

    def _can_show_untracked(self) -> bool:
        return self.request.family_permissions.can_edit

    def get_queryset(self) -> QuerySet[Person]:
        people = _filtered_people_queryset(self.request)
        if self.request.family_permissions.can_edit:
            return people

        # Person.visibility can't be expressed as a plain filter() - it's
        # relative to this one viewer's own relationship distance, not a
        # column value. PersonVisibility computes that distance once and
        # reuses it for every candidate below, instead of once per person
        # (see its own docstring and AGENTS.md).
        visibility = PersonVisibility(self.request.self_person)
        visible_ids = [person.id for person in people if visibility.can_see(person, can_edit=False)]
        return people.filter(pk__in=visible_ids)

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["query"] = self.request.GET.get("q", "").strip()
        context["can_show_untracked"] = self._can_show_untracked()
        context["show_untracked"] = self._can_show_untracked() and bool(
            self.request.GET.get("show_untracked")
        )
        return context


class PersonExportView(FamilyEditorRequiredMixin, View):
    """Owner/editor-only XLSX download of the People list, honoring its current q/show_untracked filters.

    Row fill color shows which family.branches branch each person
    descends from (blank when the family has no tree_root set, or for
    anyone branches.compute_branches couldn't place). The last column,
    "Family #", is branches.compute_family_numbers' dotted path - a
    string cell, so Excel can't read "1.10" as a number.
    """

    def get(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        # Oldest to youngest, not the People list's own name ordering -
        # dob_gregorian is the only field Person.age is actually computed
        # from, so this is exactly "by age" despite age itself being a
        # property, not a column. Nulls (no recorded Gregorian DOB) sort
        # last - there's no age to rank them by.
        people = (
            _filtered_people_queryset(request)
            .select_related("account")
            .order_by(F("dob_gregorian").asc(nulls_last=True), *Person._meta.ordering)
        )
        branches = compute_branches(request.family)
        family_numbers = compute_family_numbers(request.family)

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "People"
        sheet.append(
            [
                "First name",
                "Last name",
                "Hebrew name",
                "Date of birth (Gregorian)",
                "Date of birth (Hebrew)",
                "Age",
                "Email",
                "Phone",
                "Family #",
            ]
        )
        for cell in sheet[1]:
            cell.font = Font(bold=True)

        for person in people:
            sheet.append(
                [
                    person.first_name_en,
                    person.last_name_en,
                    person.hebrew_name or "",
                    person.dob_gregorian,
                    person.dob_hebrew_display or "",
                    None,
                    person.account.email if person.account else "",
                    person.account.phone if person.account else "",
                    family_numbers.get(person.id, ""),
                ]
            )
            # A formula, not person.age's own already-computed value - so
            # the age keeps reading correctly after the file sits around
            # a while.
            row = sheet.max_row
            # "25y 6m", or "25y" when the months part is 0.
            sheet.cell(
                row=row,
                column=6,
                value=(
                    f'=IF(D{row}="","",DATEDIF(D{row},TODAY(),"Y")&"y"'
                    f'&IF(DATEDIF(D{row},TODAY(),"YM")=0,""," "&DATEDIF(D{row},TODAY(),"YM")&"m"))'
                ),
            )
            branch_index = branches.get(person.id)
            if branch_index is not None:
                fill = PatternFill(
                    start_color=f"FF{branch_color(branch_index)}",
                    end_color=f"FF{branch_color(branch_index)}",
                    fill_type="solid",
                )
                for cell in sheet[sheet.max_row]:
                    cell.fill = fill

        response = HttpResponse(
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        generated_at = int(timezone.now().timestamp())
        filename = f"{request.family.slug}-people-{generated_at}.xlsx"
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        workbook.save(response)
        return response


class PersonDetailView(FamilyRequiredMixin, DetailView):
    model = Person
    template_name = "family/person_detail.html"
    context_object_name = "person"
    slug_field = "uuid"
    slug_url_kwarg = "uuid"

    def get_object(self, queryset: QuerySet[Person] | None = None) -> Person:
        person = super().get_object(queryset)
        if not person_is_visible(person, self.request.family):
            raise Http404
        if not person_is_visible_to(
            person, viewer=self.request.self_person, can_edit=self.request.family_permissions.can_edit
        ):
            raise Http404
        return person

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        request = self.request
        person = self.object

        can_edit = request.family_permissions.can_edit
        context["can_see_birth_year"] = can_see_birth_year(
            person,
            can_edit=can_edit,
            viewer_account_id=request.user.id,
        )

        # Person.visibility gates every OTHER person reachable from this
        # page, not just this page's own subject (already checked in
        # get_object) - a father/mother/child/spouse the viewer can't see
        # would otherwise still render as a link straight to their 404'd
        # detail page. Same "cut branch" reasoning as the family tree
        # (family.tree_chart), just for this page's own relation lists.
        visibility = PersonVisibility(request.self_person)
        father = (
            person.father if person.father and visibility.can_see(person.father, can_edit=can_edit) else None
        )
        mother = (
            person.mother if person.mother and visibility.can_see(person.mother, can_edit=can_edit) else None
        )

        children = (
            Person.objects.filter(models.Q(father=person) | models.Q(mother=person))
            .distinct()
            .order_by("dob_gregorian")
        )
        children = [c for c in children if visibility.can_see(c, can_edit=can_edit)]
        unions = list(
            Union.objects.filter(models.Q(person_a=person) | models.Q(person_b=person)).select_related(
                "person_a", "person_b"
            )
        )
        for union in unions:
            union.other_person = union.other(person)
        unions = [u for u in unions if visibility.can_see(u.other_person, can_edit=can_edit)]

        # Same "+ Add father/mother/child" placeholders as the family
        # tree (see family_tree.html's own goAddRelative()), landing on
        # the same PersonCreateView query-param contract - link_as/
        # link_of for father/mother (the new person doesn't own the
        # relationship), a plain father/mother param for a child (a real
        # field on the person being created). Built server-side here,
        # not in JS, since this page already has person/unions as real
        # objects with no anchor-lookup step needed the way the tree's
        # flat JSON does. Gated the same way "+ Add spouse" already is -
        # only for someone in the viewer's own editable family.
        context["can_add_relatives"] = (
            person.family_id == request.family.id and request.family_permissions.can_edit
        )
        if context["can_add_relatives"]:
            next_param = urlencode({"next": request.path})
            if not person.father:
                context["add_father_url"] = (
                    f"{reverse('family:person_create')}?link_as=father&link_of={person.uuid}&{next_param}"
                )
            if not person.mother:
                context["add_mother_url"] = (
                    f"{reverse('family:person_create')}?link_as=mother&link_of={person.uuid}&{next_param}"
                )
            # The other parent is prefilled too, same as the tree does,
            # when this person has a recorded spouse - whichever union
            # comes first, matching the tree's own "any spouse found"
            # simplification rather than picking a specific one.
            child_parent_field = "mother" if person.gender == Person.Gender.FEMALE else "father"
            add_child_params = {child_parent_field: str(person.uuid), "next": request.path}
            if unions:
                spouse = unions[0].other_person
                spouse_field = "mother" if spouse.gender == Person.Gender.FEMALE else "father"
                if spouse_field != child_parent_field:
                    add_child_params[spouse_field] = str(spouse.uuid)
            context["add_child_url"] = f"{reverse('family:person_create')}?{urlencode(add_child_params)}"

        # person's own family, not request.family - this page's subject
        # can be an in-law viewed from the other side of a Union. Only
        # for the person-anchored rows below - union_rows resolves its
        # own per-union channels separately, since a union's real
        # sending family (union.person_a's) isn't always this same one.
        my_channels = available_channels(request.user, family=person.family)

        available_event_types = EventType.objects.filter(
            models.Q(family__isnull=True) | models.Q(family=request.family)
        )

        # Everyone starts notified about everything - a channel shows up
        # here at all once it has a usable destination and isn't switched
        # off globally; "subscribed" reflects whether it's muted, not
        # whether anyone opted in.
        # An untracked person (notifications_enabled=False - a lineage-
        # only stub, see AGENTS.md) never gets most events computed for
        # them at all (notifications.tasks._subject_pairs), so offering
        # most toggles here would just be dead controls - except an
        # event_type.always_schedule type (Yahrzeit), which schedules
        # regardless, so its toggle is real even for an untracked person
        # (a real ancestor entered only as a lineage stub). This is
        # checked per event type, not once for the whole card, for
        # exactly that reason - see the "Notify me" card's own
        # untracked-specific message in person_detail.html for what an
        # owner/editor sees for the toggles that *are* still hidden.
        event_rows = []
        for event_type in available_event_types.filter(applies_to_union=False):
            if not person_event_type_applies(person, event_type):
                continue
            # Broadcast has no per-person override - see
            # NotificationPreference.clean() and AGENTS.md - so it
            # never gets a toggle here, only the whole-type mute on
            # My Notifications (notifications.views.SubscriptionsView).
            if event_type.code == EventType.BuiltinCode.BROADCAST:
                continue
            # These only ever apply to one gender, and stop being relevant
            # once that birthday has already passed - no point offering a
            # bar mitzvah toggle on a woman's page, or a 40-year-old's.
            if event_type.code == EventType.BuiltinCode.BAR_MITZVAH:
                if person.gender != Person.Gender.MALE:
                    continue
                if person_has_passed_coming_of_age(person):
                    continue
            if event_type.code == EventType.BuiltinCode.BAT_MITZVAH:
                if person.gender != Person.Gender.FEMALE:
                    continue
                if person_has_passed_coming_of_age(person):
                    continue
            channels = channel_rows(request.user, event_type, my_channels, person=person)
            event_rows.append({"event_type": event_type, "channels": channels})

        union_event_types = list(available_event_types.filter(applies_to_union=True))
        union_rows = []
        for union in unions:
            # Covers "not married", "either spouse has died" (no stored
            # "widowed" flip required - same reasoning as Union.is_upcoming
            # for engagements), and "either spouse is untracked" - none of
            # these ever get an Occurrence computed (notifications.tasks),
            # so a toggle here would be a dead control either way.
            if not union_is_eligible_for_notifications(union):
                continue
            # Matches resolve_audience's own resolution for a union-
            # anchored message - always union.person_a's family, not
            # necessarily this page's own subject (person can be
            # person_b of a cross-family marriage). Reusing my_channels
            # here was safe back when available_channels was purely
            # account-level, but once it started also gating on a
            # family's own sending toggle, a channel the subject's own
            # family allows but this union's real sending family
            # disables would render as a toggleable control that could
            # never actually deliver anything, with no indication to the
            # user. Skipping the union entirely when it has none - not
            # rendering it with empty toggles - matches this same
            # function's existing "don't offer a dead control" handling
            # for an untracked person/inapplicable event type above.
            union_channels = available_channels(request.user, family=union.person_a.family)
            if not union_channels:
                continue
            for event_type in union_event_types:
                # Wedding is only relevant before the wedding itself has
                # happened; Anniversary is the reverse - there's nothing
                # to celebrate the anniversary of yet. Same "stop/start
                # being relevant" pattern as the bar/bat mitzvah gating
                # above, just keyed on the wedding date instead of age.
                # Engagement follows Wedding's own gating (only relevant
                # pre-wedding), but Engagement Anniversary is deliberately
                # not gated on is_upcoming at all - unlike Wedding's own
                # Anniversary, it's meant to keep recurring indefinitely
                # alongside the real anniversary once married, not stop
                # and get replaced by it.
                if event_type.code == EventType.BuiltinCode.WEDDING and not union.is_upcoming:
                    continue
                if event_type.code == EventType.BuiltinCode.ANNIVERSARY and union.is_upcoming:
                    continue
                if event_type.code == EventType.BuiltinCode.ENGAGEMENT and not union.is_upcoming:
                    continue
                channels = channel_rows(request.user, event_type, union_channels, union=union)
                union_rows.append({"union": union, "event_type": event_type, "channels": channels})

        has_any_channel = bool(my_channels)

        context.update(
            {
                "father": father,
                "mother": mother,
                "children": children,
                "unions": unions,
                "event_rows": event_rows,
                "union_rows": union_rows,
                "has_any_channel": has_any_channel,
            }
        )
        if request.family_permissions.can_edit:
            context["history_events"] = person_history(person, unions=unions)
        context["show_kvitel"] = person.is_living and has_living_spouse_or_children(person)
        return context


def _kvitel_lines(request: HttpRequest, person: Person) -> list[KvitelLine]:
    """build_kvitel always emits at least the subject's own line, even with no living spouse/children.

    Not a meaningful kvitel on its own, so both the page and its export
    gate on the same has_living_spouse_or_children check the detail
    page's own button uses, rather than on build_kvitel's own (necessarily
    different) return value.
    """
    if not has_living_spouse_or_children(person):
        return []
    can_edit = request.family_permissions.can_edit
    return build_kvitel(person, viewer=request.self_person, can_edit=can_edit)


class KvitelAccessMixin(FamilyScopedMixin, FamilyRequiredMixin):
    """Shared by the kvitel page and its export - any family member, not owner/editor only.

    FamilyScopedMixin, not PersonDetailView's own cross-tenant allowance -
    build_kvitel walks root's entire descendant tree, not just one
    relation, so letting it start from a visible-only-through-marriage
    in-law would walk and expose that in-law's own, unrelated family far
    beyond the single person the marriage exception is meant to reveal.
    There's no contact info or birth year here either way, just living
    people's first names - lower sensitivity than the People export, so
    this doesn't need FamilyEditorRequiredMixin.
    """

    model = Person
    slug_field = "uuid"
    slug_url_kwarg = "uuid"
    family_lookup = "family"

    def get_object(self, queryset: QuerySet[Person] | None = None) -> Person:
        person = super().get_object(queryset)
        if not person_is_visible_to(
            person, viewer=self.request.self_person, can_edit=self.request.family_permissions.can_edit
        ):
            raise Http404
        return person


class PersonKvitelView(KvitelAccessMixin, DetailView):
    template_name = "family/person_kvitel.html"
    context_object_name = "person"

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["lines"] = _kvitel_lines(self.request, self.object)
        return context


class PersonKvitelExportView(KvitelAccessMixin, DetailView):
    """XLSX download of this same kvitel - one column, a border after each ends_block line."""

    def get(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        person = self.get_object()
        lines = _kvitel_lines(request, person)

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Kvitel"
        sheet.sheet_view.rightToLeft = True
        sheet.column_dimensions["A"].width = 30
        bottom_border = Border(bottom=Side(style="thin"))

        for line in lines:
            sheet.append([line.text])
            cell = sheet.cell(row=sheet.max_row, column=1)
            cell.alignment = Alignment(horizontal="right")
            if line.ends_block:
                cell.border = bottom_border

        response = HttpResponse(
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        generated_at = int(timezone.now().timestamp())
        name_slug = slugify(person.first_name_en) or "person"
        filename = f"{name_slug}-kvitel-{generated_at}.xlsx"
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        workbook.save(response)
        return response


class FamilyTreeView(FamilyRequiredMixin, DetailView):
    """Renders the full family tree via the family-chart JS library.

    Every ancestor and descendant generation is included, not just
    grandparents/grandchildren, via the family-chart JS library instead
    of a hand-rolled CSS org-chart - see family/tree_chart.py for how the
    data gets built and templates/family/family_tree.html for the
    library setup.
    """

    model = Person
    template_name = "family/family_tree.html"
    context_object_name = "person"
    slug_field = "uuid"
    slug_url_kwarg = "uuid"

    def get_object(self, queryset: QuerySet[Person] | None = None) -> Person:
        person = super().get_object(queryset)
        if not person_is_visible(person, self.request.family):
            raise Http404
        if not person_is_visible_to(
            person, viewer=self.request.self_person, can_edit=self.request.family_permissions.can_edit
        ):
            raise Http404
        return person

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        people = visible_people_queryset(self.request.family).select_related("father", "mother")
        people = visible_people_for_tree(
            people,
            viewer=self.request.self_person,
            can_edit=self.request.family_permissions.can_edit,
            keep_id=self.object.id,
        )
        context["chart_data"] = build_chart_data(
            people, main_person=self.object, editable_family_id=self.request.family.id
        )
        context["can_edit_tree"] = self.request.family_permissions.can_edit
        return context


class PersonCreateView(SuggestionApplyMixin, FamilyEditorRequiredMixin, CreateView):
    """Creates a person - also the landing point for the tree's "+ Add" placeholders.

    The family tree's "+ Add father/mother/child" placeholders (see
    family_tree.html) land here too: `father`/`mother` in the query
    string prefill those fields directly since they're real fields on the
    person being created (the "add a child" case), while
    `link_as`+`link_of` handle the reverse direction (the "add a
    father/mother" case, where the *new* person isn't the one that owns
    the relationship) by linking the existing anchor person's
    father/mother field to the newly created person after saving.

    Also the landing point for approving a suggest-add Person suggestion
    (?suggestion=<uuid>, from the review queue) - see
    SuggestionApplyMixin's own docstring.
    """

    model = Person
    form_class = PersonForm
    suggestion_target_model = "person"
    suggestion_creates_new = True
    template_name = "family/person_form.html"

    def _link_as(self) -> str | None:
        link_as = self.request.POST.get("link_as") or self.request.GET.get("link_as")
        return link_as if link_as in ("father", "mother") else None

    def _link_of(self) -> Person | None:
        link_of = self.request.POST.get("link_of") or self.request.GET.get("link_of")
        if not link_of:
            return None
        return get_object_or_404(Person, uuid=link_of, family=self.request.family)

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["family"] = self.request.family
        return kwargs

    def get_initial(self) -> dict[str, Any]:
        initial = super().get_initial()
        for field in ("father", "mother"):
            person_uuid = self.request.GET.get(field)
            if person_uuid:
                initial[field] = get_object_or_404(Person, uuid=person_uuid, family=self.request.family).pk

        link_as = self._link_as()
        if link_as == "father":
            initial["gender"] = Person.Gender.MALE
        elif link_as == "mother":
            initial["gender"] = Person.Gender.FEMALE
        return initial

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["link_as"] = self._link_as()
        context["link_of"] = self._link_of()
        context["next_url"] = self.request.GET.get("next", "")
        return context

    def form_valid(self, form: PersonForm) -> HttpResponse:
        # Occurrence recompute (this new person's, and the anchor's below)
        # happens via family.signals._recompute_person_occurrences,
        # triggered by each object's own save().
        response = super().form_valid(form)

        link_as = self._link_as()
        anchor = self._link_of()
        if link_as and anchor is not None:
            setattr(anchor, link_as, self.object)
            # A plain .save() never calls clean() - unlike PersonForm's
            # own save() (a ModelForm always runs full_clean() first) -
            # so this is the one write path that could otherwise silently
            # create the exact kind of cycle Person.clean() now rejects
            # (see AGENTS.md/a real incident: a newly-added parent whose
            # own father/mother field was mistakenly set back to the
            # person they were just added as the parent of). Validate
            # explicitly rather than let a bad link through unnoticed.
            try:
                anchor.full_clean()
            except ValidationError as exc:
                messages.error(
                    self.request,
                    f"Added {form.instance.display_name}, but couldn't set them as "
                    f"{anchor.display_name}'s {link_as}: {' '.join(exc.messages)}",
                )
            else:
                anchor.save(update_fields=[link_as])
                messages.success(
                    self.request, f"Added {form.instance.display_name} as {anchor.display_name}'s {link_as}."
                )
        else:
            messages.success(self.request, f"Added {form.instance.display_name}.")
        return response

    def get_success_url(self) -> str:
        return self.request.POST.get("next") or reverse("family:person_detail", args=[self.object.uuid])


class PersonUpdateView(SuggestionApplyMixin, FamilyScopedMixin, FamilyEditorRequiredMixin, UpdateView):
    """Editing is narrower than viewing: only this family's own records.

    Not an in-law visible only through a Union - see FamilyScopedMixin.
    Also the landing point for approving a suggested edit
    (?suggestion=<uuid>) - see SuggestionApplyMixin.
    """

    model = Person
    form_class = PersonForm
    template_name = "family/person_form.html"
    slug_field = "uuid"
    slug_url_kwarg = "uuid"
    family_lookup = "family"
    suggestion_target_model = "person"

    def get_object(self, queryset: QuerySet[Person] | None = None) -> Person:
        if self.request.GET.get("suggestion") or self.request.POST.get("suggestion"):
            # The link_with anchor of a father/mother suggestion can be a
            # cross-family in-law - a member can suggest a relationship
            # for anyone visible to them, not just their own family (same
            # reasoning as UnionCreateView.dispatch's equivalent
            # relaxation for the spouse-link case). can_edit is already
            # guaranteed by FamilyEditorRequiredMixin; SuggestionApplyMixin's
            # _suggestion_matches still 404s unless a pending suggestion
            # actually names this specific person as its link_with.
            person = get_object_or_404(Person, uuid=self.kwargs[self.slug_url_kwarg])
            if not person_is_visible(person, self.request.family):
                raise Http404
            return person
        return super().get_object(queryset)

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["family"] = self.request.family
        return kwargs

    def form_valid(self, form: PersonForm) -> HttpResponse:
        # Occurrence recompute (this person's own, and their unions' - a
        # death date recorded here affects Anniversary eligibility too)
        # happens via family.signals._recompute_person_occurrences,
        # triggered by the save() inside super().form_valid().
        response = super().form_valid(form)
        messages.success(self.request, f"Saved changes to {form.instance.display_name}.")
        return response

    def get_success_url(self) -> str:
        return reverse("family:person_detail", args=[self.object.uuid])


class PersonDeleteView(FamilyScopedMixin, FamilyOwnerRequiredMixin, DeleteView):
    model = Person
    template_name = "family/person_confirm_delete.html"
    success_url = reverse_lazy("family:person_list")
    slug_field = "uuid"
    slug_url_kwarg = "uuid"
    family_lookup = "family"

    def form_valid(self, form: forms.Form) -> HttpResponse:
        messages.success(self.request, f"Removed {self.object.display_name} from the family.")
        return super().form_valid(form)


class UnionCreateView(SuggestionApplyMixin, FamilyEditorRequiredMixin, CreateView):
    """Also the landing point for approving a suggest-add Union (?suggestion=<uuid>) - see SuggestionApplyMixin."""

    model = Union
    form_class = UnionForm
    template_name = "family/union_form.html"
    suggestion_target_model = "union"
    suggestion_creates_new = True

    def dispatch(self, request: HttpRequest, *args, **kwargs) -> HttpResponse:
        if request.GET.get("suggestion") or request.POST.get("suggestion"):
            # A suggestion's anchor can be a cross-family in-law (a
            # member can suggest a union for anyone visible to them,
            # not just their own family) - can_edit is already
            # guaranteed true here (FamilyEditorRequiredMixin), so the
            # normal same-family-only restriction below is relaxed to
            # the same cross-tenant visibility check suggestions were
            # already validated against at submission time.
            self.person_a = get_object_or_404(Person, uuid=kwargs["person_uuid"])
            if not person_is_visible(self.person_a, request.family):
                raise Http404
        else:
            # The anchor person must be in your own family - you can't
            # unilaterally add a marriage onto someone else's ledger entry.
            self.person_a = get_object_or_404(Person, uuid=kwargs["person_uuid"], family=request.family)
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self) -> dict[str, Any]:
        kwargs = super().get_form_kwargs()
        kwargs["person_a"] = self.person_a
        kwargs["family"] = self.request.family
        return kwargs

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["person_a"] = self.person_a
        existing_unions = list(
            Union.objects.filter(
                models.Q(person_a=self.person_a) | models.Q(person_b=self.person_a)
            ).select_related("person_a", "person_b")
        )
        for union in existing_unions:
            union.other_person = union.other(self.person_a)
        context["existing_unions"] = existing_unions
        context["union_status_choices"] = Union.Status.choices
        context["next_url"] = self.request.GET.get("next", "")
        return context

    def form_valid(self, form: UnionForm) -> HttpResponse:
        # Occurrence recompute happens via
        # family.signals._recompute_union_occurrences, triggered by the
        # save() inside super().form_valid() and inside
        # _apply_existing_union_status_updates()'s own union.save().
        response = super().form_valid(form)
        self._apply_existing_union_status_updates()
        messages.success(
            self.request,
            f"Added {form.instance.person_b.display_name} as {self.person_a.display_name}'s spouse.",
        )
        return response

    def _apply_existing_union_status_updates(self) -> None:
        # Adding a new spouse is exactly the moment a prior marriage's
        # status needs updating (divorced, widowed) - offer it inline
        # instead of making that a separate trip to the edit page.
        valid_statuses = {choice for choice, _ in Union.Status.choices}
        existing = Union.objects.filter(
            models.Q(person_a=self.person_a) | models.Q(person_b=self.person_a)
        ).exclude(pk=self.object.pk)
        for union in existing:
            new_status = self.request.POST.get(f"existing_union_status_{union.uuid}")
            if new_status in valid_statuses and new_status != union.status:
                union.status = new_status
                union.save(update_fields=["status"])

    def get_success_url(self) -> str:
        return self.request.POST.get("next") or reverse("family:person_detail", args=[self.person_a.uuid])


class UnionUpdateView(SuggestionApplyMixin, FamilyScopedMixin, FamilyEditorRequiredMixin, UpdateView):
    """Either side's family can keep a shared marriage record accurate.

    See FamilyScopedMixin's family_lookup list. Also the landing point
    for approving a suggested union edit (?suggestion=<uuid>) - see
    SuggestionApplyMixin.
    """

    model = Union
    form_class = UnionEditForm
    template_name = "family/union_form.html"
    suggestion_target_model = "union"
    slug_field = "uuid"
    slug_url_kwarg = "uuid"
    family_lookup = ["person_a__family", "person_b__family"]

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        context["person_a"] = self.object.person_a
        return context

    def form_valid(self, form: UnionEditForm) -> HttpResponse:
        # Occurrence recompute happens via
        # family.signals._recompute_union_occurrences, triggered by the
        # save() inside super().form_valid().
        response = super().form_valid(form)
        messages.success(self.request, "Saved changes to the marriage.")
        return response

    def get_success_url(self) -> str:
        return reverse("family:person_detail", args=[self.object.person_a.uuid])


class UnionDeleteView(FamilyScopedMixin, FamilyOwnerRequiredMixin, DeleteView):
    model = Union
    template_name = "family/union_confirm_delete.html"
    slug_field = "uuid"
    slug_url_kwarg = "uuid"
    family_lookup = ["person_a__family", "person_b__family"]

    def get_success_url(self) -> str:
        return reverse("family:person_detail", args=[self.object.person_a.uuid])

    def form_valid(self, form: forms.Form) -> HttpResponse:
        messages.success(self.request, "Removed the marriage record.")
        return super().form_valid(form)
