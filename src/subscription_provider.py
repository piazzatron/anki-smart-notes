"""
Copyright (C) 2024 Michael Piazza

This file is part of Smart Notes.

Smart Notes is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

Smart Notes is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with Smart Notes.  If not, see <https://www.gnu.org/licenses/>.
"""

from typing import Any, Literal, Optional, TypedDict, cast

from .api_client import api

LegacyPlanId = Literal["free", "free_mini_1", "small1", "medium1", "large1"]
# `free` is the plan users drop to when their trial or other access ends, with a
# daily note cap. `freemium` is the older, hand-granted Free plans.
PlanType = Literal["trial", "free", "freemium", "small", "medium", "large"]
PlanName = Literal["Free Trial", "Free", "Lite", "Standard", "Pro"]
SubscriptionStatus = Literal["active", "canceling", "expired"]
FreePlanReason = Literal["trialExpired", "trialNotes", "trialCredits", "accessEnded"]

PUBLIC_PLAN_DETAILS: dict[PlanType, tuple[LegacyPlanId, PlanName]] = {
    "trial": ("free", "Free Trial"),
    "free": ("free_mini_1", "Free"),
    "freemium": ("free_mini_1", "Free"),
    "small": ("small1", "Lite"),
    "medium": ("medium1", "Standard"),
    "large": ("large1", "Pro"),
}
PAID_PLAN_TYPES: set[PlanType] = {"small", "medium", "large"}


class VoiceRule(TypedDict):
    """Voices a plan allows: one provider's model, limited to the voices whose ID
    contains `voiceIdIncludes` ("" allows all of them)."""

    provider: str
    model: str
    voiceIdIncludes: str


class PlanInfo(TypedDict):
    # Deprecated server field retained for compatibility with older clients.
    planId: LegacyPlanId
    planType: PlanType
    planName: PlanName
    notesUsed: Optional[int]
    notesLimit: Optional[int]
    # Notes generated today (UTC) on a plan with a daily cap, else None.
    dailyNotesUsed: Optional[int]
    dailyNotesLimit: Optional[int]
    # Tutor messages today (UTC) and this cycle, and their caps, on the free
    # plan; None on other plans. Servers before the caps don't send them, so
    # read them with .get().
    tutorMessagesToday: Optional[int]
    tutorDailyLimit: Optional[int]
    tutorMessagesThisCycle: Optional[int]
    tutorCycleLimit: Optional[int]
    # Why the user moved to the free plan; None on other plans.
    freePlanReason: Optional[FreePlanReason]
    # The voices the plan allows; None when it allows every voice.
    allowedVoices: Optional[list[VoiceRule]]
    # What each image model costs next to Auto, on this plan. Servers before it don't
    # send it, so read it with .get().
    imageModelCosts: Optional[dict[str, float]]
    daysLeft: int
    # When the current cycle ends (ISO 8601). Servers before it don't send it,
    # so read it with .get().
    endsAt: Optional[str]
    totalDays: int
    textCreditsUsed: int
    tutorCreditsUsed: int
    textCreditsCapacity: int
    voiceCreditsUsed: int
    voiceCreditsCapacity: int
    imageCreditsUsed: int
    imageCreditsCapacity: int
    totalCreditsUsed: int
    totalCreditsCapacity: int
    subscriptionStatus: Optional[SubscriptionStatus]


class UserStatus(TypedDict):
    plan: PlanInfo
    email: str


class UserInfoProvider:
    async def get_user_status(self) -> UserStatus:
        response = await api.get_api_response(
            path="user",
            method="GET",
        )
        status: dict[str, Any] = await response.json()
        if status.get("error"):
            raise RuntimeError(f"User status request failed: {status['error']}")

        plan = status.get("plan")
        if not isinstance(plan, dict):
            raise RuntimeError("Authenticated user status is missing its required plan")

        email = status.get("email")
        if not isinstance(email, str) or not email:
            raise RuntimeError(
                "Authenticated user status is missing its required email"
            )

        plan_type = plan.get("planType")
        plan_id = plan.get("planId")
        plan_name = plan.get("planName")
        subscription_status = plan.get("subscriptionStatus")
        if plan_type not in PUBLIC_PLAN_DETAILS:
            raise RuntimeError(f"Unexpected public plan type: {plan_type}")
        if (plan_id, plan_name) != PUBLIC_PLAN_DETAILS[plan_type]:
            raise RuntimeError(
                f"Unexpected public plan details for {plan_type}: "
                f"{plan_id}, {plan_name}"
            )
        if plan_type in PAID_PLAN_TYPES:
            if subscription_status not in ("active", "canceling", "expired"):
                raise RuntimeError(
                    f"Unexpected paid subscription status: {subscription_status}"
                )
        elif subscription_status is not None:
            raise RuntimeError(
                f"Unexpected subscription status for {plan_type}: "
                f"{subscription_status}"
            )

        return {"plan": cast(PlanInfo, plan), "email": email}


subscription_provider = UserInfoProvider()
