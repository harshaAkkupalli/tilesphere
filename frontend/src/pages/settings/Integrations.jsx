import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Badge } from "@/components/ui/badge";
import { toast } from "sonner";
import { Plug, Activity } from "lucide-react";

function Card({ kind, cfg, onChange, onSave, onSync }) {
  const title = kind === "TALLY" ? "Tally Prime" : "SAP S/4HANA";
  const hint = kind === "TALLY"
    ? "Run Tally Prime + enable HTTP server on port 9000 → expose via ngrok (e.g. https://abc.ngrok-free.app) and paste below."
    : "api.sap.com sandbox base URL (e.g. https://sandbox.api.sap.com). Paste your free API key.";
  return (
    <div className="surface-card p-6 space-y-4" data-testid={`integration-card-${kind.toLowerCase()}`}>
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <Plug className="w-5 h-5 text-primary" />
          <div>
            <div className="font-display font-black text-lg">{title}</div>
            <div className="text-xs text-muted-foreground">{hint}</div>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <Label className="text-xs">Enabled</Label>
          <Switch checked={cfg.enabled} onCheckedChange={(v) => onChange({ ...cfg, enabled: v })} data-testid={`int-enabled-${kind.toLowerCase()}`} />
        </div>
      </div>

      <div className="grid grid-cols-2 gap-3">
        <div className="space-y-2"><Label>Base URL</Label><Input value={cfg.base_url || ""} onChange={(e) => onChange({ ...cfg, base_url: e.target.value })} placeholder={kind === "TALLY" ? "https://your-ngrok.ngrok-free.app" : "https://sandbox.api.sap.com"} data-testid={`int-url-${kind.toLowerCase()}`} /></div>
        <div className="space-y-2"><Label>{kind === "TALLY" ? "Company name" : "API Key"}</Label><Input type={kind === "SAP" ? "password" : "text"} value={(kind === "TALLY" ? cfg.company_name : cfg.api_key) || ""} onChange={(e) => onChange(kind === "TALLY" ? { ...cfg, company_name: e.target.value } : { ...cfg, api_key: e.target.value })} data-testid={`int-key-${kind.toLowerCase()}`} /></div>
        <div className="space-y-2"><Label>Mode</Label>
          <Select value={cfg.mode || "MANUAL"} onValueChange={(v) => onChange({ ...cfg, mode: v })}>
            <SelectTrigger data-testid={`int-mode-${kind.toLowerCase()}`}><SelectValue /></SelectTrigger>
            <SelectContent>{["MANUAL", "SCHEDULED", "REALTIME"].map((m) => <SelectItem key={m} value={m}>{m}</SelectItem>)}</SelectContent>
          </Select>
        </div>
      </div>
      <div className="flex gap-2">
        <Button onClick={onSave} data-testid={`int-save-${kind.toLowerCase()}`}>Save config</Button>
        <Button variant="outline" onClick={onSync} disabled={!cfg.enabled} data-testid={`int-sync-${kind.toLowerCase()}`}><Activity className="w-4 h-4 mr-1" /> Test sync</Button>
      </div>
    </div>
  );
}

export default function Integrations() {
  const [tally, setTally] = useState({ kind: "TALLY", enabled: false, base_url: "", company_name: "", mode: "MANUAL" });
  const [sap, setSap] = useState({ kind: "SAP", enabled: false, base_url: "", api_key: "", mode: "MANUAL" });
  const [logs, setLogs] = useState([]);

  const load = async () => {
    try {
      const { data } = await api.get("/integrations/config");
      const t = data.find((c) => c.kind === "TALLY"); if (t) setTally((p) => ({ ...p, ...t }));
      const s = data.find((c) => c.kind === "SAP"); if (s) setSap((p) => ({ ...p, ...s }));
      const log = await api.get("/integrations/logs", { params: { limit: 30 } });
      setLogs(log.data);
    } catch (e) { /* may be 403 if not org admin */ }
  };
  useEffect(() => { load(); }, []);

  const save = async (cfg) => {
    try { await api.post("/integrations/config", cfg); toast.success(`${cfg.kind} config saved`); load(); }
    catch (e) { toast.error(e.response?.data?.detail || "Failed"); }
  };
  const sync = async (kind) => {
    try { const { data } = await api.post("/integrations/sync", { kind, entity: "ping" }); toast.success(data.success ? `${kind} sync OK (${data.response?.status_code || ""})` : `${kind} sync failed: ${data.response?.error || data.response?.status_code}`); load(); }
    catch (e) { toast.error(e.response?.data?.detail || "Failed"); }
  };

  return (
    <div className="p-4 sm:p-6 lg:p-8 space-y-4 sm:space-y-6" data-testid="integrations-page">
      <div>
        <h1 className="font-display text-2xl sm:text-3xl font-black">Integrations</h1>
        <p className="text-muted-foreground">Tally Prime + SAP S/4HANA — paste your endpoints and TileERP will sync invoices, payments and masters.</p>
      </div>
      <Card kind="TALLY" cfg={tally} onChange={setTally} onSave={() => save(tally)} onSync={() => sync("TALLY")} />
      <Card kind="SAP" cfg={sap} onChange={setSap} onSave={() => save(sap)} onSync={() => sync("SAP")} />

      <div className="surface-card p-4 overflow-x-auto">
        <h2 className="font-display font-bold mb-3">Sync log</h2>
        <Table>
          <TableHeader><TableRow><TableHead>When</TableHead><TableHead>Kind</TableHead><TableHead>Entity</TableHead><TableHead>Status</TableHead><TableHead>Detail</TableHead></TableRow></TableHeader>
          <TableBody>
            {logs.map((l) => (
              <TableRow key={l.id} data-testid={`sync-log-${l.id}`}>
                <TableCell className="text-xs font-mono">{new Date(l.created_at).toLocaleString()}</TableCell>
                <TableCell><Badge variant="outline" className="font-mono text-[10px]">{l.kind}</Badge></TableCell>
                <TableCell className="text-xs">{l.entity}</TableCell>
                <TableCell>{l.success ? <Badge className="bg-emerald-100 text-emerald-900 font-mono text-[10px]">OK</Badge> : <Badge className="bg-red-100 text-red-900 font-mono text-[10px]">FAIL</Badge>}</TableCell>
                <TableCell className="text-xs font-mono text-muted-foreground truncate max-w-md">{l.response?.error || `${l.response?.status_code || ""} ${(l.response?.body || "").slice(0, 80)}`}</TableCell>
              </TableRow>
            ))}
            {logs.length === 0 && <TableRow><TableCell colSpan={5} className="text-center text-muted-foreground py-8">No sync attempts yet.</TableCell></TableRow>}
          </TableBody>
        </Table>
      </div>
    </div>
  );
}
