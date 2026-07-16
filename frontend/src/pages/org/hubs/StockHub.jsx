import WidgetHub from "@/components/WidgetHub";
import { Boxes, Factory, ArrowRightLeft, Warehouse, Package } from "lucide-react";

export default function StockHub() {
  const widgets = [
    { label: "Finished products (master)", description: "Product SKUs — name, code, size, design, HSN", to: "/org/stock/finished-products", icon: Package, accent: "bg-orange-500/10" },
    { label: "Raw material — daily ledger", description: "Opening/closing/consumption · Store Manager", to: "/org/stock/raw-daily", icon: Boxes, accent: "bg-blue-500/10" },
    { label: "Finished — daily ledger", description: "Opening/closing/consumption · Warehouse Manager", to: "/org/stock/finished-daily", icon: Factory, accent: "bg-emerald-500/10" },
    { label: "Raw material balances", description: "Live stock (purchased goods)", to: "/org/stock/raw", icon: Boxes },
    { label: "Finished balances", description: "Live stock (manufactured goods)", to: "/org/stock/finished", icon: Factory },
    { label: "Warehouses", description: "Maintain warehouse locations", to: "/org/stock/warehouses", icon: Warehouse },
    { label: "Stock movements", description: "All IN / OUT / TRANSFER log", to: "/org/stock/movements", icon: ArrowRightLeft },
  ];
  return <WidgetHub title="Stock & warehouse" subtitle="Daily ledgers (locked by Store/WH Manager) plus live balances and movements." widgets={widgets} testid="stock-hub" />;
}
