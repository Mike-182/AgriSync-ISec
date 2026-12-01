import csv
import random
import re
import time
from decimal import Decimal
from io import BytesIO

from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from .models import DemandRequest, Expense, Order, ProduceListing, UserProfile


def _get_user_profile(user):
    if not user.is_authenticated:
        return None
    try:
        return user.profile
    except UserProfile.DoesNotExist:
        return None


def _resolve_farmer_profile(request):
    profile = _get_user_profile(request.user)
    if profile and profile.role == "farmer":
        return profile
    return None


def _resolve_buyer_profile(request):
    profile = _get_user_profile(request.user)
    if profile and profile.role == "buyer":
        return profile
    return None


def _normalize_phone(phone):
    return "".join(ch for ch in (phone or "") if ch.isdigit())


def _is_self_dealing(farmer, buyer):
    farmer_phone = _normalize_phone(farmer.phone)
    buyer_phone = _normalize_phone(buyer.phone)
    if farmer_phone and buyer_phone and farmer_phone == buyer_phone:
        return True

    farmer_name = (farmer.full_name or "").strip().lower()
    buyer_label = (buyer.company_name or buyer.full_name or "").strip().lower()
    if farmer_name and buyer_label and farmer_name == buyer_label:
        return True

    return False


def download_order_receipt(request, order_id):
    if not request.user.is_authenticated:
        return redirect("home")

    order = get_object_or_404(
        Order.objects.select_related("listing", "farmer__user", "buyer__user"),
        id=order_id,
    )
    is_farmer = order.farmer.user_id == request.user.id
    is_buyer = order.buyer.user_id == request.user.id
    is_admin = request.user.is_staff or request.user.is_superuser

    if not (is_farmer or is_buyer or is_admin):
        return HttpResponseForbidden("You are not authorized to download this receipt.")

    if order.status != "Completed" and not is_admin:
        return HttpResponseForbidden("Official receipt is available once the farmer marks the purchase complete.")

    crop_name = order.listing.crop_name if order.listing else "Farm Produce"
    buyer_display = order.buyer.company_name or order.buyer.full_name

    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    _, height = A4

    y = height - 60
    pdf.setFont("Helvetica-Bold", 16)
    pdf.drawString(50, y, "AGRISYNC OFFICIAL ORDER RECEIPT")

    y -= 28
    pdf.setFont("Helvetica", 11)
    details = [
        f"Reference Code: {order.reference_code}",
        f"Status: {order.status}",
        f"Date Issued: {order.created_at.strftime('%Y-%m-%d %H:%M')}",
        f"Produce: {crop_name}",
        f"Quantity: {order.quantity} units",
        f"Total Amount: KES {order.total_amount:,.2f}",
        f"Farmer: {order.farmer.full_name} ({'Verified' if order.farmer.is_verified else 'Unverified'})",
        f"Buyer: {buyer_display} ({'Verified' if order.buyer.is_verified else 'Unverified'})",
    ]
    for line in details:
        pdf.drawString(50, y, line)
        y -= 22

    pdf.showPage()
    pdf.save()

    buffer.seek(0)
    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="receipt-{order.reference_code}.pdf"'
    return response


def _is_valid_ke_phone(phone):
    digits = _normalize_phone(phone)
    return bool(re.fullmatch(r"(254[71]\d{8}|0[71]\d{8})", digits))


def home(request):
    pending_reg = request.session.get("pending_registration")

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "login":
            identifier = request.POST.get("identifier", "").strip()
            password = request.POST.get("password", "")

            if not identifier or not password:
                messages.error(request, "Please enter both your phone number and password.")
                return render(request, "marketplace/index.html", {"pending_reg": pending_reg})

            existing_user = User.objects.filter(username=identifier).first()
            if existing_user and not existing_user.is_active:
                messages.error(request, "This account is suspended. Contact an administrator.")
                return render(request, "marketplace/index.html", {"pending_reg": pending_reg})

            user = authenticate(request, username=identifier, password=password)
            if user is not None:
                login(request, user)
                profile = _get_user_profile(user)
                if user.is_staff or user.is_superuser:
                    return redirect("staff_admin_dashboard")
                role = profile.role if profile else "farmer"
                return redirect("farmer_dashboard" if role == "farmer" else "buyer_dashboard")

            messages.error(request, "Invalid phone number or password.")

        elif action == "cancel_otp":
            request.session.pop("pending_registration", None)
            return redirect("home")

        elif action == "resend_otp":
            if not pending_reg:
                messages.error(request, "No pending registration found. Please fill out the form again.")
                return redirect("home")

            otp_code = f"{random.randint(100000, 999999)}"
            pending_reg["otp_code"] = otp_code
            pending_reg["expires_at"] = time.time() + 300
            request.session["pending_registration"] = pending_reg
            print(f"[AgriSync OTP] Phone: {pending_reg['phone']} | Code: {otp_code}")
            messages.info(request, f"A new 6-digit OTP was sent to {pending_reg['phone']} (Demo SMS Code: {otp_code}).")
            return redirect("home")

        elif action == "verify_otp":
            if not pending_reg:
                messages.error(request, "Your verification session expired. Please register again.")
                return redirect("home")

            entered_otp = request.POST.get("otp_code", "").strip()
            if time.time() > pending_reg.get("expires_at", 0):
                request.session.pop("pending_registration", None)
                messages.error(request, "OTP expired. Please submit your registration details again.")
                return redirect("home")

            if entered_otp != pending_reg.get("otp_code"):
                messages.error(request, "Invalid OTP code. Check the 6-digit code and try again.")
                return render(request, "marketplace/index.html", {"pending_reg": pending_reg})

            phone = pending_reg["phone"]
            if User.objects.filter(username=phone).exists():
                request.session.pop("pending_registration", None)
                messages.error(request, "An account with this phone number already exists. Please log in.")
                return redirect("home")

            role = pending_reg["role"]
            full_name = pending_reg["full_name"]
            county = pending_reg["county"]
            password = pending_reg["password"]

            user = User.objects.create_user(username=phone, password=password)
            UserProfile.objects.create(
                user=user,
                role=role,
                full_name=full_name,
                company_name="" if role == "farmer" else full_name,
                phone=phone,
                county=county,
            )
            request.session.pop("pending_registration", None)
            login(request, user)
            return redirect("farmer_dashboard" if role == "farmer" else "buyer_dashboard")

        else:
            role = request.POST.get("role", "farmer")
            full_name = request.POST.get("full_name", "").strip()
            phone = request.POST.get("phone", "").strip()
            county = request.POST.get("county", "").strip()
            password = request.POST.get("password", "")

            if not full_name or not phone or not county or not password:
                messages.error(request, "Please complete all required registration fields.")
                return render(request, "marketplace/index.html")

            if not _is_valid_ke_phone(phone):
                messages.error(request, "Enter a valid Kenyan phone number (e.g., +254712345678 or 0712345678).")
                return render(request, "marketplace/index.html")

            if User.objects.filter(username=phone).exists():
                messages.error(request, "An account with this phone number already exists. Please log in instead.")
                return render(request, "marketplace/index.html")

            has_letter = bool(re.search(r"[A-Za-z]", password))
            has_number = bool(re.search(r"\d", password))
            if len(password) < 8 or not has_letter or not has_number:
                messages.error(request, "Password must be at least 8 characters and include both letters and numbers.")
                return render(request, "marketplace/index.html")

            try:
                validate_password(password)
            except ValidationError as exc:
                messages.error(request, " ".join(exc.messages))
                return render(request, "marketplace/index.html")

            otp_code = f"{random.randint(100000, 999999)}"
            request.session["pending_registration"] = {
                "role": role,
                "full_name": full_name,
                "phone": phone,
                "county": county,
                "password": password,
                "otp_code": otp_code,
                "expires_at": time.time() + 300,
            }
            print(f"[AgriSync OTP] Phone: {phone} | Code: {otp_code}")
            messages.info(request, f"OTP sent to {phone}. Enter the 6-digit code to finish registration (Demo SMS Code: {otp_code}).")
            return redirect("home")

    return render(request, "marketplace/index.html", {"pending_reg": pending_reg})


def farmer_dashboard(request):
    farmer = _resolve_farmer_profile(request)
    if farmer is None:
        return redirect("home")

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "complete_order":
            order_id = request.POST.get("order_id")
            with transaction.atomic():
                order = (
                    Order.objects.select_for_update()
                    .filter(id=order_id, farmer=farmer, status="Pending")
                    .first()
                )
                if order:
                    order.status = "Completed"
                    order.save(update_fields=["status"])
            return redirect("farmer_dashboard")

        if action == "post_produce":
            ProduceListing.objects.create(
                farmer=farmer,
                crop_name=request.POST.get("crop_name", "").strip(),
                quantity=int(request.POST.get("quantity", 0) or 0),
                unit_price=Decimal(request.POST.get("unit_price", "0") or "0"),
            )
            return redirect("farmer_dashboard")

        if action == "log_expense":
            Expense.objects.create(
                farmer=farmer,
                category=request.POST.get("category", "").strip(),
                amount=Decimal(request.POST.get("amount", "0") or "0"),
                invoice_file=request.FILES.get("invoice_file"),
                is_tax_deductible=bool(request.POST.get("is_tax_deductible")),
            )
            return redirect("farmer_dashboard")

        if action == "update_profile":
            farmer.full_name = request.POST.get("full_name", farmer.full_name).strip()
            farmer.phone = request.POST.get("phone", farmer.phone).strip()
            farmer.county = request.POST.get("county", farmer.county).strip()
            farmer.save()
            return redirect("farmer_dashboard")

        if action == "delete_profile":
            user = farmer.user
            logout(request)
            user.delete()
            return redirect("home")

        if action == "fulfill_demand":
            demand_id = request.POST.get("demand_id")
            listing_id = request.POST.get("listing_id")
            fulfill_qty = int(request.POST.get("quantity", 0) or 0)

            with transaction.atomic():
                demand = (
                    DemandRequest.objects.select_for_update()
                    .select_related("buyer")
                    .filter(id=demand_id, status="Scanning")
                    .first()
                )
                listing = (
                    ProduceListing.objects.select_for_update()
                    .filter(id=listing_id, farmer=farmer, status="Active")
                    .first()
                )
                if demand and listing and fulfill_qty > 0 and fulfill_qty <= listing.quantity:
                    if _is_self_dealing(farmer, demand.buyer):
                        messages.error(request, "Cannot fulfill demand for an account sharing your phone number or name.")
                        return redirect("farmer_dashboard")

                    total = listing.unit_price * Decimal(fulfill_qty)
                    order_seq = Order.objects.count() + 1
                    order = Order.objects.create(
                        farmer=farmer,
                        buyer=demand.buyer,
                        listing=listing,
                        quantity=fulfill_qty,
                        total_amount=total,
                        reference_code=f"ORD-{listing.id}-{demand.buyer.id}-{order_seq}",
                        status="Pending",
                    )
                    listing.quantity -= fulfill_qty
                    if listing.quantity == 0:
                        listing.status = "Sold"
                    listing.save()

                    demand.status = "Matched"
                    demand.matched_order = order
                    demand.save()
            return redirect("farmer_dashboard")

        if action == "edit_listing":
            listing_id = request.POST.get("listing_id")
            with transaction.atomic():
                listing = (
                    ProduceListing.objects.select_for_update()
                    .filter(id=listing_id, farmer=farmer)
                    .first()
                )
                if listing:
                    crop_name = request.POST.get("crop_name", listing.crop_name).strip()
                    quantity = int(request.POST.get("quantity", listing.quantity) or 0)
                    unit_price = Decimal(request.POST.get("unit_price", listing.unit_price) or "0")
                    if crop_name and unit_price >= 0 and quantity >= 0:
                        listing.crop_name = crop_name
                        listing.quantity = quantity
                        listing.unit_price = unit_price
                        if quantity == 0:
                            listing.status = "Sold"
                        elif listing.status == "Sold":
                            listing.status = "Active"
                        listing.save()
            return redirect("farmer_dashboard")

        if action == "delete_listing":
            listing_id = request.POST.get("listing_id")
            with transaction.atomic():
                listing = (
                    ProduceListing.objects.select_for_update()
                    .filter(id=listing_id, farmer=farmer)
                    .first()
                )
                if listing:
                    listing.delete()
            return redirect("farmer_dashboard")

    produce_listings = ProduceListing.objects.filter(farmer=farmer).order_by("-created_at")
    expenses = Expense.objects.filter(farmer=farmer).order_by("-created_at")
    orders = Order.objects.filter(farmer=farmer).select_related("listing", "buyer").order_by("-created_at")
    pending_orders = orders.filter(status="Pending")
    completed_orders = orders.filter(status="Completed")

    total_sales = completed_orders.aggregate(total=Sum("total_amount"))["total"] or Decimal("0.00")
    total_expenses = expenses.filter(is_tax_deductible=True).aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    net_income = total_sales - total_expenses
    verified_receipts_count = expenses.exclude(invoice_file="").count()
    open_demand_requests = DemandRequest.objects.filter(status="Scanning").select_related("buyer").order_by(
        "-created_at"
    )
    active_listings = produce_listings.filter(status="Active", quantity__gt=0)
    ledger_entries = []
    for exp in expenses:
        ledger_entries.append({
            "date": exp.created_at.strftime("%d %b %Y"),
            "type": "Expense",
            "description": f"{exp.category} (#EXP-{exp.id})",
            "amount": exp.amount,
            "expense_id": exp.id,
            "receipt_url": exp.invoice_file.url if exp.invoice_file else "",
        })
    for order in completed_orders:
        ledger_entries.append({
            "date": order.created_at.strftime("%d %b %Y"),
            "type": "Sale",
            "description": f"{order.listing.crop_name if order.listing else 'Farm Produce'} ({order.quantity} units) • Ref #{order.reference_code}",
            "amount": order.total_amount,
            "expense_id": None,
            "receipt_url": order.receipt_file.url if order.receipt_file else f"/receipt/order/{order.id}/",
        })

    context = {
        "farmer": farmer,
        "produce_listings": produce_listings,
        "pending_orders": pending_orders,
        "ledger_entries": ledger_entries,
        "total_sales": f"{total_sales:,.2f}",
        "total_expenses": f"{total_expenses:,.2f}",
        "net_income": f"{net_income:,.2f}",
        "verified_receipts_count": verified_receipts_count,
        "open_demand_requests": open_demand_requests,
        "active_listings": active_listings,
    }
    return render(request, "marketplace/farmer_dashboard.html", context)


def download_expense_receipt(request, expense_id):
    farmer = _resolve_farmer_profile(request)
    if farmer is None:
        return redirect("home")

    expense = get_object_or_404(Expense, id=expense_id, farmer=farmer)
    if not expense.invoice_file:
        raise Http404("No receipt file attached to this expense.")
    return FileResponse(expense.invoice_file.open("rb"), as_attachment=True)


def download_kra_report(request):
    farmer = _resolve_farmer_profile(request)
    if farmer is None:
        return redirect("home")

    all_expenses = Expense.objects.filter(farmer=farmer).order_by("-created_at")
    deductible_expenses = all_expenses.filter(is_tax_deductible=True)
    non_deductible_expenses = all_expenses.filter(is_tax_deductible=False)
    orders = Order.objects.filter(farmer=farmer, status="Completed").select_related("buyer", "listing").order_by("-created_at")

    total_sales = orders.aggregate(total=Sum("total_amount"))["total"] or Decimal("0.00")
    total_deductible = deductible_expenses.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    total_non_deductible = non_deductible_expenses.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    net_taxable_income = total_sales - total_deductible
    missing_proof_count = deductible_expenses.filter(invoice_file="").count()

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="kra_report_{farmer.id}.csv"'

    writer = csv.writer(response)
    writer.writerow(["AGRISYNC KRA TAX SUMMARY & AUDIT LEDGER"])
    writer.writerow(["Farmer Name", farmer.full_name])
    writer.writerow(["County", farmer.county or "N/A"])
    writer.writerow(["Total Gross Sales (KES)", f"{total_sales:.2f}"])
    writer.writerow(["Deductible Expenses (KES)", f"{total_deductible:.2f}"])
    writer.writerow(["Non-Deductible Expenses (KES)", f"{total_non_deductible:.2f}"])
    writer.writerow(["Net Taxable Income (KES)", f"{net_taxable_income:.2f}"])
    writer.writerow(["Deductible Expenses Missing Receipt Proof", missing_proof_count])
    writer.writerow([])
    writer.writerow(["Date", "Type", "Reference / Details", "Deductible", "Receipt Proof", "Amount (KES)"])

    rows = []
    for order in orders:
        crop = order.listing.crop_name if order.listing else "Farm Produce"
        buyer_name = order.buyer.company_name or order.buyer.full_name
        has_file = bool(getattr(order, "receipt_file", None))
        rows.append((
            order.created_at,
            [
                order.created_at.strftime("%Y-%m-%d"),
                "Sale",
                f"{crop} ({order.quantity} units) - Buyer: {buyer_name} - Ref {order.reference_code}",
                "N/A (Sale)",
                "Attached" if has_file else "Generated Receipt",
                f"{order.total_amount:.2f}",
            ],
        ))

    for exp in all_expenses:
        has_file = bool(exp.invoice_file)
        if not has_file:
            proof_flag = "Missing"
        elif exp.is_tax_deductible:
            proof_flag = "Attached"
        else:
            proof_flag = "Attached (Non-Deductible)"

        rows.append((
            exp.created_at,
            [
                exp.created_at.strftime("%Y-%m-%d"),
                "Expense",
                f"{exp.category} - Ref #EXP-{exp.id}",
                "Yes" if exp.is_tax_deductible else "No",
                proof_flag,
                f"-{exp.amount:.2f}",
            ],
        ))

    rows.sort(key=lambda item: item[0], reverse=True)
    for _, row in rows:
        writer.writerow(row)

    return response


def buyer_dashboard(request):
    buyer = _resolve_buyer_profile(request)
    if buyer is None:
        return redirect("home")

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "post_demand":
            DemandRequest.objects.create(
                buyer=buyer,
                produce_name=request.POST.get("produce_name", "").strip(),
                quantity=int(request.POST.get("quantity", 0) or 0),
                target_price=Decimal(request.POST.get("target_price", "0") or "0"),
                location=request.POST.get("location", "").strip(),
            )
            return redirect("buyer_dashboard")

        if action == "buy_produce":
            listing_id = request.POST.get("listing_id")
            with transaction.atomic():
                listing = (
                    ProduceListing.objects.select_for_update()
                    .select_related("farmer")
                    .filter(id=listing_id, status="Active")
                    .first()
                )
                if listing and listing.quantity > 0:
                    if _is_self_dealing(listing.farmer, buyer):
                        messages.error(request, "Cannot purchase produce from an account sharing your phone number or name.")
                        return redirect("buyer_dashboard")

                    qty_bought = listing.quantity
                    total = listing.unit_price * Decimal(qty_bought)
                    order_seq = Order.objects.count() + 1
                    Order.objects.create(
                        farmer=listing.farmer,
                        buyer=buyer,
                        listing=listing,
                        quantity=qty_bought,
                        total_amount=total,
                        reference_code=f"ORD-{listing.id}-{buyer.id}-{order_seq}",
                        status="Pending",
                    )
                    listing.quantity = 0
                    listing.status = "Sold"
                    listing.save()
            return redirect("buyer_dashboard")

        if action == "update_profile":
            buyer.company_name = request.POST.get("company_name", buyer.company_name).strip()
            buyer.full_name = request.POST.get("contact_person", buyer.full_name).strip()
            buyer.phone = request.POST.get("phone", buyer.phone).strip()
            buyer.county = request.POST.get("county", buyer.county).strip()
            buyer.save()
            return redirect("buyer_dashboard")

        if action == "delete_profile":
            user = buyer.user
            logout(request)
            user.delete()
            return redirect("home")

    available_supplies = ProduceListing.objects.filter(status="Active").select_related("farmer").order_by("-created_at")
    demand_requests = DemandRequest.objects.filter(buyer=buyer).order_by("-created_at")
    orders = Order.objects.filter(buyer=buyer).select_related("listing").order_by("-created_at")

    buyer_orders = []
    for req in demand_requests:
        buyer_orders.append({
            "request_id": f"REQ-{req.id}",
            "produce_name": req.produce_name,
            "quantity": req.quantity,
            "target_price": f"{req.target_price:,.2f}",
            "status": req.status,
            "receipt_url": "",
        })
    for order in orders:
        is_done = order.status == "Completed"
        buyer_orders.append({
            "request_id": order.reference_code,
            "produce_name": order.listing.crop_name if order.listing else "Farm Produce",
            "quantity": order.quantity,
            "target_price": f"{order.total_amount:,.2f}",
            "status": "Completed" if is_done else "Pending Farmer Confirmation",
            "receipt_url": (order.receipt_file.url if order.receipt_file else f"/receipt/order/{order.id}/") if is_done else "",
        })

    context = {
        "buyer": buyer,
        "available_supplies": available_supplies,
        "buyer_orders": buyer_orders,
        "active_orders_count": orders.count(),
        "pending_requests_count": demand_requests.filter(status="Scanning").count(),
    }
    return render(request, "marketplace/buyer_dashboard.html", context)


def logout_view(request):
    logout(request)
    return redirect("home")


def _is_admin(user):
    return bool(user and user.is_authenticated and (user.is_staff or user.is_superuser))


def staff_admin_dashboard(request):
    if not _is_admin(request.user):
        return redirect("home")

    if request.method == "POST":
        action = request.POST.get("action")
        profile_id = request.POST.get("profile_id")

        if action in {"verify_user", "suspend_user", "unsuspend_user"} and profile_id:
            try:
                with transaction.atomic():
                    profile = (
                        UserProfile.objects.select_for_update()
                        .select_related("user")
                        .filter(id=profile_id)
                        .first()
                    )
                    if profile:
                        if action == "verify_user":
                            profile.is_verified = True
                            profile.is_suspended = False
                            profile.user.is_active = True
                        elif action == "suspend_user":
                            profile.is_suspended = True
                            profile.user.is_active = False
                        elif action == "unsuspend_user":
                            profile.is_suspended = False
                            profile.user.is_active = True
                        profile.save(update_fields=["is_verified", "is_suspended"])
                        profile.user.save(update_fields=["is_active"])
            except IntegrityError:
                messages.error(request, "Could not update user status due to a database conflict.")
            return redirect("staff_admin_dashboard")

        if action == "delete_listing":
            listing_id = request.POST.get("listing_id")
            ProduceListing.objects.filter(id=listing_id).delete()
            return redirect("staff_admin_dashboard")

        if action == "complete_order":
            order_id = request.POST.get("order_id")
            with transaction.atomic():
                order = Order.objects.select_for_update().filter(id=order_id, status="Pending").first()
                if order:
                    order.status = "Completed"
                    order.save(update_fields=["status"])
            return redirect("staff_admin_dashboard")

    search_q = request.GET.get("q", "").strip()
    role_filter = request.GET.get("role", "").strip()
    status_filter = request.GET.get("status", "").strip()

    profiles_qs = UserProfile.objects.select_related("user").order_by("-created_at")
    if role_filter in {"farmer", "buyer"}:
        profiles_qs = profiles_qs.filter(role=role_filter)
    if status_filter == "verified":
        profiles_qs = profiles_qs.filter(is_verified=True, is_suspended=False)
    elif status_filter == "pending":
        profiles_qs = profiles_qs.filter(is_verified=False, is_suspended=False)
    elif status_filter == "suspended":
        profiles_qs = profiles_qs.filter(is_suspended=True)
    if search_q:
        profiles_qs = (
            profiles_qs.filter(full_name__icontains=search_q)
            | UserProfile.objects.select_related("user").filter(company_name__icontains=search_q)
            | UserProfile.objects.select_related("user").filter(phone__icontains=search_q)
            | UserProfile.objects.select_related("user").filter(county__icontains=search_q)
        )

    total_users = UserProfile.objects.count()
    verified_users_count = UserProfile.objects.filter(is_verified=True, is_suspended=False).count()
    suspended_users_count = UserProfile.objects.filter(is_suspended=True).count()
    total_volume = Order.objects.filter(status="Completed").aggregate(total=Sum("total_amount"))["total"] or Decimal("0.00")
    active_listings_count = ProduceListing.objects.filter(status="Active").count()
    open_demands_count = DemandRequest.objects.filter(status="Scanning").count()
    recent_listings = ProduceListing.objects.select_related("farmer").order_by("-created_at")[:10]
    recent_orders = Order.objects.select_related("farmer", "buyer", "listing").order_by("-created_at")[:10]

    context = {
        "total_users": total_users,
        "verified_users_count": verified_users_count,
        "suspended_users_count": suspended_users_count,
        "total_volume": f"{total_volume:,.2f}",
        "active_listings_count": active_listings_count,
        "open_demands_count": open_demands_count,
        "user_profiles": profiles_qs,
        "recent_listings": recent_listings,
        "recent_orders": recent_orders,
        "search_q": search_q,
        "role_filter": role_filter,
        "status_filter": status_filter,
    }
    return render(request, "marketplace/admin_dashboard.html", context)


def download_admin_report(request):
    if not _is_admin(request.user):
        return HttpResponseForbidden("Admin access required.")

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="agrisync_admin_market_report.csv"'

    writer = csv.writer(response)
    writer.writerow(["AGRISYNC PLATFORM MARKET & TRANSACTION REPORT"])
    writer.writerow(["Section", "Reference / ID", "Party / Details", "Quantity", "Amount (KES)", "Status"])

    for listing in ProduceListing.objects.select_related("farmer").order_by("-created_at"):
        writer.writerow([
            "Supply Listing",
            f"LST-{listing.id}",
            f"{listing.crop_name} (Farmer: {listing.farmer.full_name})",
            listing.quantity,
            f"{listing.unit_price:.2f}",
            listing.status,
        ])

    for req in DemandRequest.objects.select_related("buyer").order_by("-created_at"):
        writer.writerow([
            "Demand Request",
            f"REQ-{req.id}",
            f"{req.produce_name} (Buyer: {req.buyer.company_name or req.buyer.full_name})",
            req.quantity,
            f"{req.target_price:.2f}",
            req.status,
        ])

    for order in Order.objects.select_related("farmer", "buyer", "listing").order_by("-created_at"):
        crop = order.listing.crop_name if order.listing else "Farm Produce"
        writer.writerow([
            "Order",
            order.reference_code,
            f"{crop} | Farmer: {order.farmer.full_name} -> Buyer: {order.buyer.company_name or order.buyer.full_name}",
            order.quantity,
            f"{order.total_amount:.2f}",
            order.status,
        ])

    return response