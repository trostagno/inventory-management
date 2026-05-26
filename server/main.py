from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from typing import List, Optional
from pydantic import BaseModel
from datetime import datetime, timedelta
from mock_data import inventory_items, orders, demand_forecasts, backlog_items, spending_summary, monthly_spending, category_spending, recent_transactions, purchase_orders, restock_orders

app = FastAPI(title="Factory Inventory Management System")

# Quarter mapping for date filtering
QUARTER_MAP = {
    'Q1-2025': ['2025-01', '2025-02', '2025-03'],
    'Q2-2025': ['2025-04', '2025-05', '2025-06'],
    'Q3-2025': ['2025-07', '2025-08', '2025-09'],
    'Q4-2025': ['2025-10', '2025-11', '2025-12']
}

def filter_by_month(items: list, month: Optional[str]) -> list:
    """Filter items by month/quarter based on order_date field"""
    if not month or month == 'all':
        return items

    if month.startswith('Q'):
        # Handle quarters
        if month in QUARTER_MAP:
            months = QUARTER_MAP[month]
            return [item for item in items if any(m in item.get('order_date', '') for m in months)]
    else:
        # Direct month match
        return [item for item in items if month in item.get('order_date', '')]

    return items

def apply_filters(items: list, warehouse: Optional[str] = None, category: Optional[str] = None,
                 status: Optional[str] = None) -> list:
    """Apply common filters to a list of items"""
    filtered = items

    if warehouse and warehouse != 'all':
        filtered = [item for item in filtered if item.get('warehouse') == warehouse]

    if category and category != 'all':
        filtered = [item for item in filtered if item.get('category', '').lower() == category.lower()]

    if status and status != 'all':
        filtered = [item for item in filtered if item.get('status', '').lower() == status.lower()]

    return filtered

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Data models
class InventoryItem(BaseModel):
    id: str
    sku: str
    name: str
    category: str
    warehouse: str
    quantity_on_hand: int
    reorder_point: int
    unit_cost: float
    location: str
    last_updated: str

class Order(BaseModel):
    id: str
    order_number: str
    customer: str
    items: List[dict]
    status: str
    order_date: str
    expected_delivery: str
    total_value: float
    actual_delivery: Optional[str] = None
    warehouse: Optional[str] = None
    category: Optional[str] = None

class DemandForecast(BaseModel):
    id: str
    item_sku: str
    item_name: str
    current_demand: int
    forecasted_demand: int
    trend: str
    period: str

class BacklogItem(BaseModel):
    id: str
    order_id: str
    item_sku: str
    item_name: str
    quantity_needed: int
    quantity_available: int
    days_delayed: int
    priority: str
    has_purchase_order: Optional[bool] = False

class PurchaseOrder(BaseModel):
    id: str
    backlog_item_id: str
    supplier_name: str
    quantity: int
    unit_cost: float
    expected_delivery_date: str
    status: str
    created_date: str
    notes: Optional[str] = None

class CreatePurchaseOrderRequest(BaseModel):
    backlog_item_id: str
    supplier_name: str
    quantity: int
    unit_cost: float
    expected_delivery_date: str
    notes: Optional[str] = None

class RestockRecommendation(BaseModel):
    sku: str
    name: str
    category: str
    current_stock: int
    forecasted_demand: int
    shortfall: int
    unit_cost: float
    estimated_cost: float
    trend: str
    within_budget: bool

class RestockRecommendationsResponse(BaseModel):
    budget: float
    total_recommended_cost: float
    remaining_budget: float
    items: List[RestockRecommendation]

class RestockOrderItemRequest(BaseModel):
    sku: str
    quantity: int

class CreateRestockOrderRequest(BaseModel):
    items: List[RestockOrderItemRequest]
    budget: Optional[float] = None

class RestockOrderItem(BaseModel):
    sku: str
    name: str
    category: str
    quantity: int
    unit_cost: float
    total_cost: float
    lead_time_days: int

class RestockOrder(BaseModel):
    id: str
    order_number: str
    status: str
    order_date: str
    items: List[RestockOrderItem]
    total_cost: float
    budget: Optional[float] = None
    lead_time_days: int
    expected_delivery: str

# Restocking helpers
def get_category_lead_times() -> dict:
    """Average delivery lead time (days) per category, derived from order history.

    Lead time = expected_delivery - order_date for each historical order.
    Returns a dict of {category: avg_days} plus a '_default' overall average
    used as a fallback for categories with no order history.
    """
    totals, counts = {}, {}
    overall_total, overall_count = 0, 0

    for order in orders:
        try:
            order_date = datetime.fromisoformat(order["order_date"])
            expected = datetime.fromisoformat(order["expected_delivery"])
        except (KeyError, TypeError, ValueError):
            # Skip orders with missing or malformed dates
            continue

        days = (expected - order_date).days
        if days <= 0:
            continue

        category = order.get("category")
        if category:
            totals[category] = totals.get(category, 0) + days
            counts[category] = counts.get(category, 0) + 1
        overall_total += days
        overall_count += 1

    lead_times = {category: round(totals[category] / counts[category]) for category in totals}
    # Fallback when a category has never been ordered before (14 days if no history at all)
    lead_times["_default"] = round(overall_total / overall_count) if overall_count else 14
    return lead_times

def build_restock_candidates() -> list:
    """Join demand forecasts with inventory to find items whose forecasted demand
    exceeds total stock on hand (summed across warehouses). Sorted by shortfall,
    largest first, so the budget is allocated to the biggest gaps."""
    candidates = []
    for forecast in demand_forecasts:
        sku = forecast["item_sku"]
        matching_items = [item for item in inventory_items if item["sku"] == sku]
        if not matching_items:
            # Some forecast rows use a different SKU scheme than inventory (e.g. SNR-420 vs
            # TMP-201), so fall back to matching on product name before giving up
            matching_items = [item for item in inventory_items if item["name"] == forecast["item_name"]]
        if not matching_items:
            # No inventory record at all - no stock level or unit cost to base a recommendation on
            continue

        total_on_hand = sum(item["quantity_on_hand"] for item in matching_items)
        shortfall = forecast["forecasted_demand"] - total_on_hand
        if shortfall <= 0:
            # Current stock already covers forecasted demand
            continue

        unit_cost = matching_items[0]["unit_cost"]
        candidates.append({
            # Use the inventory SKU (not the forecast SKU) so that placing an order with this
            # SKU always resolves against inventory, even when the forecast row was name-matched
            "sku": matching_items[0]["sku"],
            "name": forecast["item_name"],
            "category": matching_items[0]["category"],
            "current_stock": total_on_hand,
            "forecasted_demand": forecast["forecasted_demand"],
            "shortfall": shortfall,
            "unit_cost": unit_cost,
            "estimated_cost": round(shortfall * unit_cost, 2),
            "trend": forecast["trend"],
        })

    candidates.sort(key=lambda c: c["shortfall"], reverse=True)
    return candidates

# API endpoints
@app.get("/")
def root():
    return {"message": "Factory Inventory Management System API", "version": "1.0.0"}

@app.get("/api/inventory", response_model=List[InventoryItem])
def get_inventory(
    warehouse: Optional[str] = None,
    category: Optional[str] = None
):
    """Get all inventory items with optional filtering"""
    return apply_filters(inventory_items, warehouse, category)

@app.get("/api/inventory/{item_id}", response_model=InventoryItem)
def get_inventory_item(item_id: str):
    """Get a specific inventory item"""
    item = next((item for item in inventory_items if item["id"] == item_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")
    return item

@app.get("/api/orders", response_model=List[Order])
def get_orders(
    warehouse: Optional[str] = None,
    category: Optional[str] = None,
    status: Optional[str] = None,
    month: Optional[str] = None
):
    """Get all orders with optional filtering"""
    filtered_orders = apply_filters(orders, warehouse, category, status)
    filtered_orders = filter_by_month(filtered_orders, month)
    return filtered_orders

@app.get("/api/orders/{order_id}", response_model=Order)
def get_order(order_id: str):
    """Get a specific order"""
    order = next((order for order in orders if order["id"] == order_id), None)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    return order

@app.get("/api/demand", response_model=List[DemandForecast])
def get_demand_forecasts():
    """Get demand forecasts"""
    return demand_forecasts

@app.get("/api/backlog", response_model=List[BacklogItem])
def get_backlog():
    """Get backlog items with purchase order status"""
    # Add has_purchase_order flag to each backlog item
    result = []
    for item in backlog_items:
        item_dict = dict(item)
        # Check if this backlog item has a purchase order
        has_po = any(po["backlog_item_id"] == item["id"] for po in purchase_orders)
        item_dict["has_purchase_order"] = has_po
        result.append(item_dict)
    return result

@app.get("/api/dashboard/summary")
def get_dashboard_summary(
    warehouse: Optional[str] = None,
    category: Optional[str] = None,
    status: Optional[str] = None,
    month: Optional[str] = None
):
    """Get summary statistics for dashboard with optional filtering"""
    # Filter inventory
    filtered_inventory = apply_filters(inventory_items, warehouse, category)

    # Filter orders
    filtered_orders = apply_filters(orders, warehouse, category, status)
    filtered_orders = filter_by_month(filtered_orders, month)

    total_inventory_value = sum(item["quantity_on_hand"] * item["unit_cost"] for item in filtered_inventory)
    low_stock_items = len([item for item in filtered_inventory if item["quantity_on_hand"] <= item["reorder_point"]])
    pending_orders = len([order for order in filtered_orders if order["status"] in ["Processing", "Backordered"]])
    total_backlog_items = len(backlog_items)

    return {
        "total_inventory_value": round(total_inventory_value, 2),
        "low_stock_items": low_stock_items,
        "pending_orders": pending_orders,
        "total_backlog_items": total_backlog_items,
        "total_orders_value": sum(order["total_value"] for order in filtered_orders)
    }

@app.get("/api/restock/recommendations", response_model=RestockRecommendationsResponse)
def get_restock_recommendations(budget: float = Query(..., ge=0)):
    """Recommend items to restock within the given budget.

    Items with a shortfall (forecasted demand > stock on hand) are ranked by
    shortfall size; the budget is then allocated greedily from the largest
    shortfall down. Items that don't fit are still returned with
    within_budget=False so the client can show what extra budget would cover.
    """
    candidates = build_restock_candidates()

    remaining = budget
    total_recommended = 0.0
    items = []
    for candidate in candidates:
        # Greedy allocation: take the full restock quantity if it fits in what's left,
        # otherwise skip and keep trying smaller-shortfall items further down the list
        within_budget = candidate["estimated_cost"] <= remaining
        if within_budget:
            remaining = round(remaining - candidate["estimated_cost"], 2)
            total_recommended = round(total_recommended + candidate["estimated_cost"], 2)
        items.append({**candidate, "within_budget": within_budget})

    return {
        "budget": budget,
        "total_recommended_cost": total_recommended,
        "remaining_budget": round(budget - total_recommended, 2),
        "items": items,
    }

@app.get("/api/restock/orders", response_model=List[RestockOrder])
def get_restock_orders():
    """Get all submitted restocking orders (in-memory, newest first)"""
    return list(reversed(restock_orders))

@app.post("/api/restock/orders", response_model=RestockOrder, status_code=201)
def create_restock_order(request: CreateRestockOrderRequest):
    """Submit a restocking order.

    Per-item lead time is the average historical delivery time for the item's
    category (see get_category_lead_times); the order-level lead time is the
    longest item lead time, which also drives expected_delivery.
    """
    if not request.items:
        raise HTTPException(status_code=400, detail="Restock order must contain at least one item")

    lead_times = get_category_lead_times()
    order_items = []
    total_cost = 0.0
    max_lead_time = 0

    for line in request.items:
        if line.quantity <= 0:
            raise HTTPException(status_code=400, detail=f"Quantity for {line.sku} must be greater than zero")

        matching_items = [item for item in inventory_items if item["sku"] == line.sku]
        if not matching_items:
            raise HTTPException(status_code=404, detail=f"SKU {line.sku} not found in inventory")

        unit_cost = matching_items[0]["unit_cost"]
        category = matching_items[0]["category"]
        lead_time = lead_times.get(category, lead_times["_default"])
        line_total = round(line.quantity * unit_cost, 2)

        total_cost = round(total_cost + line_total, 2)
        max_lead_time = max(max_lead_time, lead_time)
        order_items.append({
            "sku": line.sku,
            "name": matching_items[0]["name"],
            "category": category,
            "quantity": line.quantity,
            "unit_cost": unit_cost,
            "total_cost": line_total,
            "lead_time_days": lead_time,
        })

    now = datetime.now()
    new_order = {
        "id": str(len(restock_orders) + 1),
        "order_number": f"RST-2025-{len(restock_orders) + 1:04d}",
        "status": "Submitted",
        "order_date": now.strftime("%Y-%m-%dT%H:%M:%S"),
        "items": order_items,
        "total_cost": total_cost,
        "budget": request.budget,
        "lead_time_days": max_lead_time,
        "expected_delivery": (now + timedelta(days=max_lead_time)).strftime("%Y-%m-%dT%H:%M:%S"),
    }
    restock_orders.append(new_order)
    return new_order

@app.get("/api/spending/summary")
def get_spending_summary():
    """Get spending summary statistics"""
    return spending_summary

@app.get("/api/spending/monthly")
def get_monthly_spending():
    """Get monthly spending breakdown"""
    return monthly_spending

@app.get("/api/spending/categories")
def get_category_spending():
    """Get spending by category"""
    return category_spending

@app.get("/api/spending/transactions")
def get_recent_transactions():
    """Get recent transactions"""
    return recent_transactions

@app.get("/api/reports/quarterly")
def get_quarterly_reports():
    """Get quarterly performance reports"""
    # Calculate quarterly statistics from orders
    quarters = {}

    for order in orders:
        order_date = order.get('order_date', '')
        # Determine quarter
        if '2025-01' in order_date or '2025-02' in order_date or '2025-03' in order_date:
            quarter = 'Q1-2025'
        elif '2025-04' in order_date or '2025-05' in order_date or '2025-06' in order_date:
            quarter = 'Q2-2025'
        elif '2025-07' in order_date or '2025-08' in order_date or '2025-09' in order_date:
            quarter = 'Q3-2025'
        elif '2025-10' in order_date or '2025-11' in order_date or '2025-12' in order_date:
            quarter = 'Q4-2025'
        else:
            continue

        if quarter not in quarters:
            quarters[quarter] = {
                'quarter': quarter,
                'total_orders': 0,
                'total_revenue': 0,
                'delivered_orders': 0,
                'avg_order_value': 0
            }

        quarters[quarter]['total_orders'] += 1
        quarters[quarter]['total_revenue'] += order.get('total_value', 0)
        if order.get('status') == 'Delivered':
            quarters[quarter]['delivered_orders'] += 1

    # Calculate averages and fulfillment rate
    result = []
    for q, data in quarters.items():
        if data['total_orders'] > 0:
            data['avg_order_value'] = round(data['total_revenue'] / data['total_orders'], 2)
            data['fulfillment_rate'] = round((data['delivered_orders'] / data['total_orders']) * 100, 1)
        result.append(data)

    # Sort by quarter
    result.sort(key=lambda x: x['quarter'])
    return result

@app.get("/api/reports/monthly-trends")
def get_monthly_trends():
    """Get month-over-month trends"""
    months = {}

    for order in orders:
        order_date = order.get('order_date', '')
        if not order_date:
            continue

        # Extract month (format: YYYY-MM-DD)
        month = order_date[:7]  # Gets YYYY-MM

        if month not in months:
            months[month] = {
                'month': month,
                'order_count': 0,
                'revenue': 0,
                'delivered_count': 0
            }

        months[month]['order_count'] += 1
        months[month]['revenue'] += order.get('total_value', 0)
        if order.get('status') == 'Delivered':
            months[month]['delivered_count'] += 1

    # Convert to list and sort
    result = list(months.values())
    result.sort(key=lambda x: x['month'])
    return result

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)
