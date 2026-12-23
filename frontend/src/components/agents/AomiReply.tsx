"use client";

import { useEffect, useState, type ReactNode } from "react";
import {
  aomiIconUrl,
  factForReference,
  hideOpenReference,
  labelForReference,
  type AomiReplyReferences,
} from "@/lib/aomiReply";

const iconCache = new Map<string, string | null>();

function sanitizeSvg(svg: string): string | null {
  if (!svg.includes("<svg") || /<script/i.test(svg)) return null;
  return svg
    .replace(/\son[a-z]+\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)/gi, "")
    .replace(/javascript:/gi, "");
}

function TokenMark({ icon, symbol }: { icon?: string; symbol?: string }) {
  const url = aomiIconUrl(icon);
  const [svg, setSvg] = useState<string | null>(() => (url ? iconCache.get(url) ?? null : null));
  const letters = [...(symbol?.trim() || "?")].slice(0, 2).join("");

  useEffect(() => {
    if (!url) return;
    const cached = iconCache.get(url);
    if (cached !== undefined) {
      setSvg(cached);
      return;
    }
    let cancelled = false;
    void fetch(url)
      .then(async (res) => {
        if (!res.ok) throw new Error("icon");
        const text = sanitizeSvg(await res.text());
        if (!text) throw new Error("icon");
        iconCache.set(url, text);
        if (!cancelled) setSvg(text);
      })
      .catch(() => {
        iconCache.set(url, null);
        if (!cancelled) setSvg(null);
      });
    return () => {
      cancelled = true;
    };
  }, [url]);

  if (!svg) {
    return (
      <span
        aria-hidden="true"
        className="inline-flex size-[0.95em] shrink-0 items-center justify-center rounded-full border border-current/30 text-[0.55em] font-semibold leading-none"
      >
        {letters}
      </span>
    );
  }
  return (
    <span
      aria-hidden="true"
      className="inline-flex size-[0.95em] shrink-0 items-center justify-center [&>svg]:block [&>svg]:size-full"
      // Aomi token marks are monochrome SVGs from aomi.chat.
      dangerouslySetInnerHTML={{ __html: svg.replace(/<svg\b/, '<svg fill="currentColor"') }}
    />
  );
}

function WalletMark() {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 24 24"
      className="size-[0.9em] shrink-0 opacity-80"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
    >
      <rect x="3" y="6" width="18" height="13" rx="2" />
      <path d="M16 12.5h3" />
    </svg>
  );
}

function ReferenceChip({
  id,
  references,
}: {
  id: string;
  references?: AomiReplyReferences;
}) {
  const fact = factForReference(id, references);
  const label = labelForReference(id, fact);
  if (!label) return null;
  const kind = fact?.chip?.kind || id.split(":")[0];
  const showToken = kind === "token" || kind === "amount" || kind === "contract" || kind === "asset";
  const showWallet = kind === "wallet" || id.startsWith("wallet:");
  return (
    <span className="inline-flex items-center gap-[0.28em] align-[-0.15em] font-medium leading-none text-foreground [overflow-wrap:anywhere]">
      {showToken && <TokenMark icon={fact?.chip?.icon} symbol={fact?.chip?.symbol || label} />}
      {showWallet && !showToken && <WalletMark />}
      <span>{label}</span>
    </span>
  );
}

function renderInline(text: string, references: AomiReplyReferences | undefined, keyBase: string) {
  const nodes: ReactNode[] = [];
  const pattern = /(\*\*[^*]+\*\*)|(`[^`]+`)|(\{\{[^{}\s]{1,240}\}\})/g;
  let last = 0;
  let i = 0;
  for (const match of text.matchAll(pattern)) {
    const index = match.index ?? 0;
    if (index > last) nodes.push(text.slice(last, index));
    const token = match[0];
    if (token.startsWith("**")) {
      nodes.push(
        <strong key={`${keyBase}-b-${i}`} className="font-semibold text-foreground">
          {token.slice(2, -2)}
        </strong>
      );
    } else if (token.startsWith("`")) {
      nodes.push(
        <code
          key={`${keyBase}-c-${i}`}
          className="rounded border border-grid bg-surface/60 px-1 py-0.5 font-mono text-[0.85em]"
        >
          {token.slice(1, -1)}
        </code>
      );
    } else {
      const id = token.slice(2, -2);
      nodes.push(<ReferenceChip key={`${keyBase}-r-${i}`} id={id} references={references} />);
    }
    last = index + token.length;
    i += 1;
  }
  if (last < text.length) nodes.push(text.slice(last));
  return nodes;
}

function blocksOf(text: string): string[] {
  return text.replace(/\r\n/g, "\n").split(/\n{2,}/);
}

export function AomiReply({
  text,
  references,
}: {
  text: string;
  references?: AomiReplyReferences;
}) {
  const source = hideOpenReference(text);
  if (!source) return null;
  return (
    <div className="space-y-2.5 text-sm leading-relaxed">
      {blocksOf(source).map((block, blockIndex) => {
        const lines = block.split("\n");
        const bullets = lines.every((line) => /^\s*[-*]\s+/.test(line));
        const numbered = lines.every((line) => /^\s*\d+[.)]\s+/.test(line));
        if (bullets || numbered) {
          const List = numbered ? "ol" : "ul";
          return (
            <List
              key={blockIndex}
              className={`ml-4 space-y-1 ${numbered ? "list-decimal" : "list-disc"} marker:text-muted-foreground`}
            >
              {lines.map((line, lineIndex) => (
                <li key={lineIndex}>
                  {renderInline(
                    line.replace(/^\s*(?:[-*]|\d+[.)])\s+/, ""),
                    references,
                    `${blockIndex}-${lineIndex}`
                  )}
                </li>
              ))}
            </List>
          );
        }
        return (
          <p key={blockIndex} className="whitespace-pre-wrap">
            {lines.map((line, lineIndex) => (
              <span key={lineIndex}>
                {lineIndex > 0 && <br />}
                {renderInline(line, references, `${blockIndex}-${lineIndex}`)}
              </span>
            ))}
          </p>
        );
      })}
    </div>
  );
}
