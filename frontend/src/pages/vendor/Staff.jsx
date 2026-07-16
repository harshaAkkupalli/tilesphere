import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { useAuth } from "@/contexts/AuthContext";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Badge } from "@/components/ui/badge";
import { toast } from "sonner";
import { UserPlus } from "lucide-react";

function statusBadge(status) {
  const map = {
    APPROVED: "bg-emerald-100 text-emerald-900 border-emerald-200",
    PENDING_APPROVAL: "bg-yellow-100 text-yellow-900 border-yellow-200",
    SUSPENDED: "bg-orange-100 text-orange-900 border-orange-200",
    REJECTED: "bg-red-100 text-red-900 border-red-200",
  };
  return <Badge variant="outline" className={`${map[status] || ""} font-mono text-[10px]`}>{status}</Badge>;
}

export default function VendorStaff() {
  const { user } = useAuth();
  const [staff, setStaff] = useState([]);
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState({ email: "", full_name: "", password: "" });
  const [busy, setBusy] = useState(false);

  const load = async () => {
    try { const { data } = await api.get("/vendor/staff"); setStaff(data); }
    catch (e) { toast.error(e.response?.data?.detail || "Failed to load staff"); }
  };
  useEffect(() => { if (user?.role === "VENDOR_ADMIN") load(); }, [user]);

  if (user?.role !== "VENDOR_ADMIN") {
    return (
      <div className="p-4 sm:p-6 lg:p-8" data-testid="staff-no-access">
        <div className="surface-card p-8 text-center text-muted-foreground">Only Vendor Admin can manage staff.</div>
      </div>
    );
  }

  const submit = async () => {
    setBusy(true);
    try {
      await api.post("/vendor/staff", form);
      toast.success("Staff invited — awaiting Super Admin approval");
      setOpen(false); setForm({ email: "", full_name: "", password: "" });
      load();
    } catch (e) { toast.error(e.response?.data?.detail || "Failed"); }
    finally { setBusy(false); }
  };

  return (
    <div className="p-4 sm:p-6 lg:p-8 space-y-4 sm:space-y-6" data-testid="vendor-staff">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="font-display text-2xl sm:text-3xl font-black">Team &amp; staff</h1>
          <p className="text-muted-foreground">Invite users into your tenant. They'll need Super Admin approval before accessing the portal.</p>
        </div>
        <Dialog open={open} onOpenChange={setOpen}>
          <DialogTrigger asChild>
            <Button data-testid="invite-staff-btn"><UserPlus className="w-4 h-4 mr-1" /> Invite staff</Button>
          </DialogTrigger>
          <DialogContent data-testid="invite-staff-dialog">
            <DialogHeader><DialogTitle>Invite a staff member</DialogTitle></DialogHeader>
            <div className="space-y-3">
              <div className="space-y-2"><Label>Full name</Label><Input value={form.full_name} onChange={(e) => setForm({ ...form, full_name: e.target.value })} data-testid="staff-name-input" /></div>
              <div className="space-y-2"><Label>Work email</Label><Input type="email" value={form.email} onChange={(e) => setForm({ ...form, email: e.target.value })} data-testid="staff-email-input" /></div>
              <div className="space-y-2"><Label>Temporary password</Label><Input type="password" value={form.password} onChange={(e) => setForm({ ...form, password: e.target.value })} data-testid="staff-password-input" /></div>
              <Button onClick={submit} disabled={busy} data-testid="staff-submit-btn">{busy ? "Inviting…" : "Send invite"}</Button>
            </div>
          </DialogContent>
        </Dialog>
      </div>

      <div className="surface-card p-6 overflow-x-auto">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Name</TableHead>
              <TableHead>Email</TableHead>
              <TableHead>Role</TableHead>
              <TableHead>Status</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {staff.map((s) => (
              <TableRow key={s.id}>
                <TableCell className="font-medium">{s.full_name}</TableCell>
                <TableCell className="text-sm">{s.email}</TableCell>
                <TableCell className="font-mono text-xs">{s.role}</TableCell>
                <TableCell>{statusBadge(s.account_status)}</TableCell>
              </TableRow>
            ))}
            {staff.length === 0 && (
              <TableRow><TableCell colSpan={4} className="text-center text-muted-foreground py-6">No team members yet.</TableCell></TableRow>
            )}
          </TableBody>
        </Table>
      </div>
    </div>
  );
}
