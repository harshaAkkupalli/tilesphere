import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Badge } from "@/components/ui/badge";
import { toast } from "sonner";
import { Plus, Factory } from "lucide-react";

export default function Production() {
  const [items, setItems] = useState([]);
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState({ product_name: "", quantity: 0, target_date: "", batch_number: "" });

  const load = async () => { const { data } = await api.get("/manufacturing/production-orders"); setItems(data); };
  useEffect(() => { load(); }, []);

  const submit = async () => {
    try { await api.post("/manufacturing/production-orders", { ...form, quantity: Number(form.quantity) }); toast.success("Production order created"); setOpen(false); load(); }
    catch (e) { toast.error(e.response?.data?.detail || "Failed"); }
  };
  const advance = async (id, stage) => { try { await api.post(`/manufacturing/production-orders/${id}/stage`, { stage }); toast.success(`Advanced to ${stage}`); load(); } catch (e) { toast.error(e.response?.data?.detail || "Failed"); } };

  const STAGES = ["RAW_MATERIAL", "KILN_FIRING", "QA", "DISPATCHED"];

  return (
    <div className="p-4 sm:p-6 lg:p-8 space-y-4 sm:space-y-6" data-testid="production-page">
      <div className="flex items-center justify-between">
        <div><h1 className="font-display text-2xl sm:text-3xl font-black">Production orders</h1><p className="text-muted-foreground">Raw material → Kiln firing → QA → Dispatched.</p></div>
        <Dialog open={open} onOpenChange={setOpen}>
          <DialogTrigger asChild><Button data-testid="new-prod-btn"><Plus className="w-4 h-4 mr-1" /> New order</Button></DialogTrigger>
          <DialogContent data-testid="prod-dialog">
            <DialogHeader><DialogTitle>New production order</DialogTitle></DialogHeader>
            <div className="space-y-3">
              <div className="space-y-2"><Label>Product</Label><Input value={form.product_name} onChange={(e) => setForm({ ...form, product_name: e.target.value })} data-testid="prod-name" /></div>
              <div className="grid grid-cols-2 gap-3">
                <div className="space-y-2"><Label>Quantity</Label><Input type="number" value={form.quantity} onChange={(e) => setForm({ ...form, quantity: e.target.value })} data-testid="prod-qty" /></div>
                <div className="space-y-2"><Label>Target date</Label><Input type="date" value={form.target_date} onChange={(e) => setForm({ ...form, target_date: e.target.value })} /></div>
              </div>
              <div className="space-y-2"><Label>Batch number (optional)</Label><Input value={form.batch_number} onChange={(e) => setForm({ ...form, batch_number: e.target.value })} /></div>
              <Button onClick={submit} data-testid="prod-save">Create</Button>
            </div>
          </DialogContent>
        </Dialog>
      </div>
      <div className="space-y-3">
        {items.map((o) => {
          const idx = STAGES.indexOf(o.current_stage);
          return (
            <div key={o.id} className="surface-card p-5" data-testid={`prod-card-${o.id}`}>
              <div className="flex items-start justify-between">
                <div>
                  <div className="label-overline">{o.number}</div>
                  <div className="font-display text-lg font-black mt-1">{o.product_name}</div>
                  <div className="text-xs text-muted-foreground font-mono mt-1">{o.quantity} units · Batch {o.batch_number}</div>
                </div>
                <Badge variant="outline" className="font-mono text-[10px]">{o.status}</Badge>
              </div>
              <div className="mt-4 grid grid-cols-4 gap-2">
                {STAGES.map((s, i) => (
                  <div key={s} className={`p-3 rounded-md border ${i === idx ? "border-primary bg-primary/5" : i < idx ? "border-border bg-muted" : "border-dashed border-border"}`}>
                    <div className="label-overline">{s.replace("_", " ")}</div>
                    {i > idx && <Button size="sm" variant="ghost" className="mt-1 h-7 text-xs" onClick={() => advance(o.id, s)} data-testid={`prod-advance-${o.id}-${s}`}>Mark</Button>}
                    {i === idx && <div className="text-xs mt-1 text-primary font-semibold">active</div>}
                    {i < idx && <div className="text-xs mt-1 text-muted-foreground">✓ done</div>}
                  </div>
                ))}
              </div>
            </div>
          );
        })}
        {items.length === 0 && <div className="surface-card p-8 text-center text-muted-foreground" data-testid="prod-empty">No production orders yet.</div>}
      </div>
    </div>
  );
}
