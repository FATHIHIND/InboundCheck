"""
InboundCheck - Stripe Billing API Routes (v1)
=============================================
Endpoints for creating Stripe Checkout Sessions, Customer Billing Portals,
and handling Stripe subscription lifecycle webhooks with 3-day trial logic.
"""

from fastapi import APIRouter, HTTPException, Request, Query, status, Depends
from pydantic import BaseModel, Field, EmailStr
from typing import Optional, Dict, Any
from datetime import datetime, timezone
import json
import logging

from app.core.config import settings
from app.core.security import get_current_user_id
from app.services.billing.stripe_service import stripe_service, PLAN_PRICING, TIER_LIMITS
from app.services.supabase_client import supabase_service
from app.core.tier_guards import parse_utc_datetime, is_trial_expired

logger = logging.getLogger("BillingRoutes")

router = APIRouter(prefix="/billing", tags=["Stripe Billing & Subscriptions"])


class CreateCheckoutRequest(BaseModel):
    email: Optional[str] = "merchant@store.com"
    plan_tier: Optional[str] = Field(default=None, description="starter | growth | agency")
    price_id: Optional[str] = Field(default=None, description="Deprecated client price_id (strictly validated against server plan_tier)")
    shop_domain: Optional[str] = Field(default=None, description="Connected Shopify shop domain")
    billing_provider: Optional[str] = Field(default=None, description="shopify | stripe")
    billing_cycle: Optional[str] = Field(default="monthly", description="monthly | annual")
    domain: Optional[str] = None
    return_url: Optional[str] = None
    success_url: Optional[str] = None
    cancel_url: Optional[str] = None


class CustomerPortalRequest(BaseModel):
    customer_id: Optional[str] = None
    return_url: Optional[str] = None


@router.get("/subscription")
async def get_user_subscription(user_id: str = Depends(get_current_user_id)):
    """
    Get authenticated user's active subscription tier, status, trial metadata, and domain quota usage.
    """
    profile = supabase_service.get_user_profile(user_id) or {}
    tier = (profile.get("subscription_tier") or profile.get("tier") or "starter").lower()
    sub_status = (profile.get("subscription_status") or "trialing").lower()
    trial_ends_at_str = profile.get("trial_ends_at")
    stripe_customer_id = profile.get("stripe_customer_id")
    domain_count = supabase_service.get_user_domain_count(user_id)

    # Check trial expiration
    trial_days_remaining = 0
    if sub_status == "trialing":
        if is_trial_expired(profile):
            sub_status = "expired"
            if profile:
                supabase_service.update_user_profile(user_id, {"subscription_status": "expired"})
        elif trial_ends_at_str:
            dt = parse_utc_datetime(trial_ends_at_str)
            if dt:
                diff = dt - datetime.now(timezone.utc)
                trial_days_remaining = max(0, round(diff.total_seconds() / 86400, 1))

    return {
        "success": True,
        "tier": tier,
        "subscription_tier": tier,
        "subscription_status": sub_status,
        "trial_ends_at": trial_ends_at_str,
        "trial_days_remaining": trial_days_remaining,
        "has_stripe_customer": bool(stripe_customer_id),
        "domain_count": domain_count,
        "domain_limit": TIER_LIMITS.get(tier, 1),
        "current_period_end": profile.get("current_period_end"),
    }


@router.get("/plans")
async def get_subscription_plans(user_id: str = Depends(get_current_user_id)):
    """
    List active SaaS subscription tiers, features, and price points.
    """
    price_map = {
        "starter": settings.STRIPE_PRICE_STARTER,
        "growth": settings.STRIPE_PRICE_GROWTH,
        "agency": getattr(settings, "STRIPE_PRICE_AGENCY", "price_agency_monthly"),
    }
    enriched = []
    for plan in PLAN_PRICING.values():
        p = dict(plan)
        p["price_id"] = price_map.get(p["id"], "")
        enriched.append(p)
    return {
        "plans": enriched
    }


@router.post("/create-checkout-session")
@router.post("/checkout-session")
async def create_checkout_session(
    payload: CreateCheckoutRequest,
    user_id: str = Depends(get_current_user_id),
):
    """
    Create a Stripe Checkout Session for subscription upgrade supporting:
    - Starter: $9/mo (1 Domain cap, manual DNS snippets, basic Telegram alerts)
    - Growth: $29/mo (3 Domains cap, SPF Merge Engine, 1-Click DNS Auto-Fix, 48-72h Risk Forecast)
    - Agency: $79/mo (20 Domains cap, Multi-Store Management, Priority Audits)
    """
    try:
        # 1. Server-authoritative resolution of plan_tier
        raw_tier = (payload.plan_tier or (payload.price_id if payload.price_id and not payload.price_id.startswith("price_") else None) or "growth").strip().lower()
        plan_tier = stripe_service.resolve_tier(raw_tier)

        # 2. Strict validation: client can never select or alter Stripe Price ID
        if payload.price_id is not None and str(payload.price_id).strip() != "":
            raw_p = str(payload.price_id).strip()
            configured_price_id = stripe_service.prices.get(plan_tier)
            allowed_identifiers = {plan_tier, raw_tier}
            if configured_price_id:
                allowed_identifiers.add(configured_price_id)
            if plan_tier == "agency":
                ent_p = getattr(settings, "STRIPE_PRICE_ENTERPRISE", None)
                if ent_p:
                    allowed_identifiers.add(ent_p)
                allowed_identifiers.add("enterprise")

            if raw_p not in allowed_identifiers:
                logger.warning(
                    f"Price mismatch rejected: user={user_id}, plan_tier={plan_tier}, "
                    f"supplied_price_id={raw_p}, expected={configured_price_id}"
                )
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Price mismatch: client-provided price_id does not match server-resolved plan tier '{plan_tier}'",
                )

        # 3. Detect Shopify App Store Origin (Hybrid Checkout Engine)
        shopify_stores = supabase_service.get_user_stores(user_id)
        target_store = None
        if payload.shop_domain:
            target_store = next((s for s in shopify_stores if s.get("shop_domain") == payload.shop_domain), None)
        if not target_store and payload.billing_provider == "shopify":
            target_store = next((s for s in shopify_stores if s.get("is_active", True)), None)
        if not target_store:
            # Check if merchant has an active connected Shopify store
            target_store = next((s for s in shopify_stores if s.get("is_active", True) and s.get("access_token_encrypted")), None)

        if target_store and target_store.get("access_token_encrypted"):
            try:
                from app.services.shopify.shopify_service import shopify_service
                from app.services.shopify.shopify_billing_service import shopify_billing_service
                
                shop_domain = target_store.get("shop_domain")
                access_token = shopify_service.decrypt_token(target_store["access_token_encrypted"])

                callback_return_url = (
                    f"{settings.FRONTEND_URL}/api/v1/shopify/billing/callback"
                    f"?shop={shop_domain}&user_id={user_id}&plan_tier={plan_tier}"
                )

                confirmation_url = await shopify_billing_service.create_shopify_recurring_charge(
                    shop_domain=shop_domain,
                    access_token=access_token,
                    plan_name=plan_tier,
                    return_url=callback_return_url,
                )

                return {
                    "success": True,
                    "url": confirmation_url,
                    "checkout_url": confirmation_url,
                    "confirmation_url": confirmation_url,
                    "billing_provider": "shopify",
                    "plan_tier": plan_tier,
                    "shop": shop_domain,
                }
            except Exception as shop_err:
                logger.warning(f"Shopify Billing charge creation error: {shop_err}")
                if payload.billing_provider == "shopify":
                    raise HTTPException(
                        status_code=500,
                        detail=f"Failed to generate Shopify recurring billing charge: {shop_err}"
                    )
                # If shopify wasn't explicitly forced, gracefully fall through to standard Stripe

        # 4. Direct Web Signups: Route through standard Stripe Checkout
        user_email = payload.email
        if not user_email or user_email == "merchant@store.com":
            profile = supabase_service.get_user_profile(user_id)
            if profile and profile.get("email"):
                user_email = profile["email"]

        session_data = await stripe_service.create_checkout_session(
            user_id=user_id,
            plan_tier=plan_tier,
            email=user_email,
            return_url=payload.return_url,
            success_url=payload.success_url,
            cancel_url=payload.cancel_url,
            price_id=payload.price_id,
        )
        target_url = session_data.get("url") or session_data.get("checkout_url")
        return {
            "success": True,
            "url": target_url,
            "checkout_url": target_url,
            "billing_provider": "stripe",
            **session_data,
        }
    except HTTPException:
        raise
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
    except Exception as e:
        logger.error(f"Error creating checkout session: {e}")
        raise HTTPException(status_code=500, detail="Failed to create checkout session")


@router.post("/customer-portal")
async def create_customer_portal(
    payload: CustomerPortalRequest,
    user_id: str = Depends(get_current_user_id),
):
    """
    Create a Stripe Customer Portal Session for managing active payment methods and invoices.
    Enforces strict tenant boundary on customer_id to prevent BOLA/IDOR vulnerabilities.
    """
    profile = supabase_service.get_user_profile(user_id) or {}
    owner_customer_id = profile.get("stripe_customer_id")

    supplied_customer = payload.customer_id.strip() if payload.customer_id and payload.customer_id.strip() else None
    if supplied_customer:
        if not owner_customer_id or supplied_customer != owner_customer_id:
            logger.warning(
                f"BOLA attempt detected in customer-portal: user_id={user_id} supplied foreign customer_id={payload.customer_id}"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: customer ID does not belong to authenticated user",
            )

    try:
        portal_data = await stripe_service.create_customer_portal_session(
            user_id=user_id,
            customer_id=owner_customer_id,
            return_url=payload.return_url,
        )
        return {"success": True, **portal_data}
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: customer ID does not belong to authenticated user",
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating customer portal session: {e}")
        raise HTTPException(status_code=500, detail="Failed to create customer portal session")


@router.get("/invoices")
async def get_billing_invoices(
    customer_id: Optional[str] = Query(None, description="Optional customer ID for backward compatibility"),
    limit: int = Query(10, ge=1, le=50),
    user_id: str = Depends(get_current_user_id),
):
    """
    Retrieve paid and processing Stripe invoice receipts for the authenticated user.
    Enforces strict tenant boundary on customer_id to prevent BOLA/IDOR vulnerabilities.
    """
    profile = supabase_service.get_user_profile(user_id) or {}
    owner_customer_id = profile.get("stripe_customer_id")

    supplied_customer = customer_id.strip() if customer_id and customer_id.strip() else None
    if supplied_customer:
        if not owner_customer_id or supplied_customer != owner_customer_id:
            logger.warning(
                f"BOLA attempt detected in invoices: user_id={user_id} supplied foreign customer_id={customer_id}"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: customer ID does not belong to authenticated user",
            )

    try:
        invoices = await stripe_service.get_customer_invoices(
            user_id=user_id,
            customer_id=owner_customer_id,
            limit=limit,
        )
        return {"success": True, "invoices": invoices, "total": len(invoices)}
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: customer ID does not belong to authenticated user",
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching invoices for {user_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to retrieve billing invoices")


@router.post("/webhook")
async def stripe_webhook_handler(request: Request):
    """
    Process incoming Stripe webhooks (checkout.session.completed, customer.subscription.updated, customer.subscription.deleted).
    Enforces payload size cap (1MB), timestamp tolerance (±300s), and idempotency.
    """
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > 1024 * 1024:
                raise HTTPException(status_code=413, detail="Payload exceeds maximum limit of 1MB")
        except ValueError:
            pass

    payload_bytes = await request.body()
    if len(payload_bytes) > 1024 * 1024:
        raise HTTPException(status_code=413, detail="Payload exceeds maximum limit of 1MB")

    sig_header = request.headers.get("Stripe-Signature", "")
    if not stripe_service.verify_webhook_signature(payload_bytes, sig_header):
        try:
            from app.services.alerting.ops_alert_service import ops_alert_service
            import asyncio
            asyncio.create_task(
                ops_alert_service.dispatch_incident(
                    fingerprint="ALERT-STRIPE-WEBHOOK-SIG",
                    severity="P1",
                    summary="Stripe Webhook Signature Verification Failed",
                    details={
                        "path": "/api/v1/billing/webhook",
                        "reason": "invalid_signature_or_expired_timestamp",
                        "sig_header_present": bool(sig_header),
                        "payload_size": len(payload_bytes),
                    },
                )
            )
        except Exception:
            pass
        raise HTTPException(status_code=400, detail="Invalid Stripe webhook signature or expired timestamp")

    try:
        event = json.loads(payload_bytes.decode("utf-8"))
        result = stripe_service.process_webhook_event(event)
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Webhook processing error: {e}")
        try:
            from app.services.alerting.ops_alert_service import ops_alert_service
            import asyncio
            asyncio.create_task(
                ops_alert_service.dispatch_incident(
                    fingerprint="ALERT-STRIPE-WEBHOOK-PROCESS",
                    severity="P1",
                    summary="Stripe Webhook Payload Processing Failed",
                    details={
                        "path": "/api/v1/billing/webhook",
                        "error_type": type(e).__name__,
                        "error_msg": str(e)[:200],
                    },
                )
            )
        except Exception:
            pass
        raise HTTPException(status_code=400, detail="Failed to parse Stripe webhook payload")
