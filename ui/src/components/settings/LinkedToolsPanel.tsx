import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { Badge, Button, Card, ErrorNote } from "@/components/ui";
import { api } from "@/lib/api";
import type { LinkedOverview, LinkedSession } from "@/lib/types";

/** Settings → Your tools: Pantheon as an MCP server in Claude Code, Codex or any MCP tool,
 * so their sessions show here while you keep working in them. */
export function LinkedToolsPanel() {
  const [data, setData] = useState<LinkedOverview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notes, setNotes] = useState<string[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const load = useCallback(() => {
    api
      .linked()
      .then(setData)
      .catch((e) => setError((e as Error).message));
  }, []);
  useEffect(load, [load]);

  const run = async (key: string, job: () => Promise<{ notes: string[] }>) => {
    setBusy(key);
    setError(null);
    try {
      setNotes((await job()).notes);
      load();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(null);
    }
  };

  if (!data) return error ? <ErrorNote error={error} /> : null;
  const { setup, sessions } = data;
  const claude = setup.claude;
  return (
    <div className="space-y-4">
      <Card className="space-y-3 p-5 text-sm">
        <div className="font-semibold">Pantheon in your own tools</div>
        <div className="text-ink-2">
          Add Pantheon to Claude Code, Codex or any tool that takes MCP servers, and keep working there as usual. Each folder you work in becomes
          an organization named after it, with an agent for each tool working there: Claude Code and Codex in the same project share one
          organization. Their sessions show up as you work: prompts, tool calls, plan, replies and tokens, live in the office, Sessions and
          Activity. Ask the session to
          &ldquo;open Pantheon&rdquo; to jump straight to it. It can also report progress, read what you write to it here, and ask you a question
          here when you&apos;re away from the terminal.
        </div>
        <ToolRow
          name="Claude Code"
          detail="Every step of each session, from its transcript."
          connected={claude.connected}
          busy={busy === "claude-code"}
          onToggle={() => void run("claude-code", () => (claude.connected ? api.disconnectLinked("claude-code") : api.connectLinked("claude-code")))}
        >
          {claude.connected && (
            <label className="mt-1.5 flex items-center gap-2 text-xs text-ink-2">
              <input
                type="checkbox"
                checked={claude.steer}
                disabled={busy !== null}
                onChange={(e) => void run("steer", () => api.connectLinked("claude-code", e.target.checked))}
              />
              Let your messages from Pantheon reach a reply in progress (adds hooks to ~/.claude/settings.json; yours stay)
            </label>
          )}
        </ToolRow>
        <ToolRow
          name="Codex"
          detail="Every step of each session, from its transcript."
          connected={setup.codex.connected}
          busy={busy === "codex"}
          onToggle={() => void run("codex", () => (setup.codex.connected ? api.disconnectLinked("codex") : api.connectLinked("codex")))}
        />
        <div className="rounded-md border border-line px-3 py-2">
          <div className="font-medium">Any other tool</div>
          <div className="text-xs text-ink-3">
            Cursor, Gemini CLI, Windsurf, VS Code and others: add the server below in its MCP settings. Its sessions show what they report to
            Pantheon.
          </div>
        </div>
        {notes.length > 0 && (
          <ul className="list-disc space-y-0.5 pl-5 text-xs text-ink-2">
            {notes.map((n) => (
              <li key={n}>{n}</li>
            ))}
          </ul>
        )}
        <ErrorNote error={error} />
      </Card>

      <Card className="space-y-2 p-5 text-sm">
        <div className="flex items-center gap-2">
          <span className="font-semibold">Sessions</span>
          <Button size="sm" variant="ghost" className="ml-auto" onClick={load}>
            Refresh
          </Button>
        </div>
        {sessions.length === 0 ? (
          <div className="text-ink-3">None yet. Add Pantheon to a tool above, then start a new session in it.</div>
        ) : (
          <div className="space-y-3">
            {byFolder(sessions).map(([orgId, group]) => (
              <div key={orgId}>
                <div className="flex items-baseline gap-2">
                  <Link href={`/org/${orgId}`} className="font-medium hover:underline">
                    {group[0].orgName}
                  </Link>
                  <span className="min-w-0 truncate font-mono text-[11px] text-ink-3">{group[0].folder}</span>
                </div>
                <ul className="divide-y divide-line pl-3">
                  {group.map((s) => (
                    <li key={s.agentId} className="flex items-center gap-3 py-1.5">
                      <div className="min-w-0 flex-1">
                        <Link href={`/org/${s.orgId}/sessions?agent=${s.agentId}`} className="hover:underline">
                          {s.name}
                        </Link>
                        {s.detail && <div className="truncate text-xs text-ink-2">{s.detail}</div>}
                      </div>
                      <Badge tone={s.working ? "ok" : "neutral"}>{s.working ? "working" : s.status}</Badge>
                    </li>
                  ))}
                </ul>
              </div>
            ))}
          </div>
        )}
      </Card>

      <Card className="space-y-3 p-5 text-sm">
        <div className="font-semibold">Add it yourself</div>
        <Snippet label="Claude Code" text={claude.mcpCommand} />
        <Snippet label="Codex: add to ~/.codex/config.toml" text={setup.codex.toml} />
        <Snippet label="Any MCP tool (its mcpServers settings)" text={JSON.stringify(setup.other.mcpServers, null, 2)} />
        <Snippet label="A tool that takes a URL, or one on another computer (with the access code as a Bearer token)" text={setup.other.http} />
        <Snippet label="Claude Code hooks, for messages that reach a reply in progress (merge into ~/.claude/settings.json)" text={JSON.stringify(claude.hooks, null, 2)} />
      </Card>
    </div>
  );
}

/** Sessions by their folder's organization, the most recently busy first. */
function byFolder(sessions: LinkedSession[]): [string, LinkedSession[]][] {
  const groups = new Map<string, LinkedSession[]>();
  for (const s of sessions) groups.set(s.orgId, [...(groups.get(s.orgId) ?? []), s]);
  return [...groups.entries()];
}

function ToolRow({
  name,
  detail,
  connected,
  busy,
  onToggle,
  children,
}: {
  name: string;
  detail: string;
  connected: boolean;
  busy: boolean;
  onToggle: () => void;
  children?: React.ReactNode;
}) {
  return (
    <div className="rounded-md border border-line px-3 py-2">
      <div className="flex items-center gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2 font-medium">
            {name}
            {connected && <Badge tone="ok">added</Badge>}
          </div>
          <div className="text-xs text-ink-3">{detail}</div>
        </div>
        <Button size="sm" variant={connected ? "ghost" : "primary"} disabled={busy} onClick={onToggle}>
          {busy ? "Working…" : connected ? "Remove" : "Add Pantheon"}
        </Button>
      </div>
      {children}
    </div>
  );
}

function Snippet({ label, text }: { label: string; text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div>
      <div className="mb-1 flex items-center gap-2 text-xs text-ink-2">
        <span className="min-w-0 flex-1">{label}</span>
        <Button
          size="sm"
          variant="ghost"
          onClick={() =>
            void navigator.clipboard.writeText(text).then(() => {
              setCopied(true);
              setTimeout(() => setCopied(false), 1500);
            })
          }
        >
          {copied ? "Copied" : "Copy"}
        </Button>
      </div>
      <pre className="max-h-48 overflow-auto rounded-md bg-panel-2 px-2.5 py-1.5 font-mono text-[11px] whitespace-pre">{text}</pre>
    </div>
  );
}
