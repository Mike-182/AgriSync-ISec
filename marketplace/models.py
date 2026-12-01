from django.conf import settings
from django.db import models


class UserProfile(models.Model):
    ROLE_CHOICES = [
        ('farmer', 'Farmer'),
        ('buyer', 'Buyer'),
    ]

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='profile')
    role = models.CharField(max_length=10, choices=ROLE_CHOICES)
    full_name = models.CharField(max_length=150)
    company_name = models.CharField(max_length=150, blank=True)
    phone = models.CharField(max_length=20)
    kra_pin = models.CharField(max_length=20, blank=True)
    county = models.CharField(max_length=100)
    is_verified = models.BooleanField(default=False)
    is_suspended = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.phone and self.user.username != self.phone:
            self.user.username = self.phone
            self.user.save(update_fields=["username"])

    def __str__(self):
        return f"{self.full_name} ({self.phone})"

class ProduceListing(models.Model):
    STATUS_CHOICES = [
        ('Pending', 'Pending'),
        ('Active', 'Active'),
        ('Sold', 'Sold'),
    ]

    farmer = models.ForeignKey(UserProfile, on_delete=models.CASCADE, related_name='produce_listings')
    crop_name = models.CharField(max_length=150)
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=12, decimal_places=2)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='Active')
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.crop_name} - {self.quantity} units"


class Expense(models.Model):
    farmer = models.ForeignKey(UserProfile, on_delete=models.CASCADE, related_name='expenses')
    category = models.CharField(max_length=100)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    invoice_file = models.FileField(upload_to='receipts/expenses/', blank=True, null=True)
    is_tax_deductible = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.category} - KES {self.amount}"


class DemandRequest(models.Model):
    STATUS_CHOICES = [
        ('Scanning', 'Scanning Supply'),
        ('Matched', 'Matched'),
    ]

    buyer = models.ForeignKey(UserProfile, on_delete=models.CASCADE, related_name='demand_requests')
    produce_name = models.CharField(max_length=150)
    quantity = models.PositiveIntegerField()
    target_price = models.DecimalField(max_digits=12, decimal_places=2)
    location = models.CharField(max_length=150)
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default='Scanning')
    matched_order = models.OneToOneField(
        'Order',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='fulfilled_demand',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.produce_name} ({self.quantity} units)"


class Order(models.Model):
    farmer = models.ForeignKey(UserProfile, on_delete=models.CASCADE, related_name='farmer_orders')
    buyer = models.ForeignKey(UserProfile, on_delete=models.CASCADE, related_name='buyer_orders')
    listing = models.ForeignKey(ProduceListing, on_delete=models.SET_NULL, null=True, blank=True)
    quantity = models.PositiveIntegerField()
    total_amount = models.DecimalField(max_digits=12, decimal_places=2)
    receipt_file = models.FileField(upload_to='receipts/orders/', blank=True, null=True)
    reference_code = models.CharField(max_length=40, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    STATUS_CHOICES = [
        ("Pending", "Pending Farmer Confirmation"),
        ("Completed", "Completed"),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="Pending")

    def __str__(self):
        return f"{self.reference_code} - KES {self.total_amount}"