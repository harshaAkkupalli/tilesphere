import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { toast } from "sonner";
import { CheckCircle2, Circle } from "lucide-react";

const STAGES = [
  { key: "RAW_MATERIAL", label: "Raw Material", color: "#A8A29E" },
  { key: "KILN_FIRING", label: "Kiln Firing", color: "#C85A32" },
  { key: "QA", label: "QA Inspection", color: "#EAB308" },
  { key: "DISPATCHED", label: "Dispatched", color: "#2E7D32" },
];

export default function VendorManufacturing() {
  const [orders, setOrders] = useState([]);

  const load = async () => {
    const { data } = await api.get("/orders");
    setOrders(data);
  };
  useEffect(() => { load(); }, []);

  const advance = async (orderId, stage) => {
    try {
      await api.post(`/orders/${orderId}/milestone`, { stage });
      toast.success(`Marked ${stage.replace("_", " ")}`);
      load();
    } catch (e) { toast.error(e.response?.data?.detail || "Failed"); }
  };

  return (
    <div className="p-4 sm:p-6 lg:p-8 space-y-4 sm:space-y-6" data-testid="vendor-manufacturing">
      <div>
        <h1 className="font-display text-2xl sm:text-3xl font-black">Manufacturing milestones</h1>
        <p className="text-muted-foreground">Raw Material → Kiln Firing → QA → Dispatched.</p>
      </div>

      <div className="space-y-4">
        {orders.map((o) => {
          const currentIdx = STAGES.findIndex((s) => s.key === o.current_stage);
          return (
            <div key={o.id} className="surface-card p-6" data-testid={`order-card-${o.id}`}>
              <div className="flex items-start justify-between">
                <div>
                  <div className="label-overline">Order #{o.id.slice(0, 8)}</div>
                  <div className="font-display text-lg font-black mt-1">{o.tile_size} · {o.finish}</div>
                  <div className="text-xs text-muted-foreground font-mono mt-1">{o.quantity_boxes} boxes · {o.buyer_email}</div>
                </div>
                <div className="font-display font-black text-primary">₹{(o.total_price || 0).toLocaleString()}</div>
              </div>

              <div className="mt-6 relative">
                <div className="absolute top-4 left-4 right-4 h-1 bg-border" />
                <div
                  className="absolute top-4 left-4 h-1 bg-primary transition-all"
                  style={{ width: `calc(${(currentIdx / (STAGES.length - 1)) * 100}% - ${currentIdx === STAGES.length - 1 ? 0 : 0}px)` }}
                />
                <div className="relative grid grid-cols-4 gap-2">
                  {STAGES.map((s, i) => {
                    const done = i < currentIdx;
                    const active = i === currentIdx;
                    return (
                      <div key={s.key} className="flex flex-col items-center text-center">
                        <div
                          className={`w-9 h-9 rounded-full grid place-items-center border-2 ${active ? "border-primary bg-card pulse-dot" : done ? "border-primary bg-primary" : "border-border bg-card"}`}
                          style={{ color: s.color }}
                          data-testid={`stage-${s.key}-${o.id}`}
                        >
                          {done ? <CheckCircle2 className="w-4 h-4 text-primary-foreground" /> : <Circle className="w-3 h-3" style={{ color: active ? s.color : "currentColor" }} />}
                        </div>
                        <div className={`mt-2 text-xs font-semibold ${active ? "text-foreground" : "text-muted-foreground"}`}>{s.label}</div>
                        {!done && !active && (
                          <Button size="sm" variant="ghost" className="mt-1 h-7 text-xs" onClick={() => advance(o.id, s.key)} data-testid={`advance-${s.key}-${o.id}`}>Mark</Button>
                        )}
                      </div>
                    );
                  })}
                </div>
              </div>
            </div>
          );
        })}
        {orders.length === 0 && <div className="surface-card p-8 text-center text-sm text-muted-foreground" data-testid="manufacturing-empty">No active orders yet.</div>}
      </div>
    </div>
  );
}
