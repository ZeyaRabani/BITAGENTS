export type AomiReplyChip = {
  kind?: string;
  label?: string;
  icon?: string;
  symbol?: string;
  chain?: string;
  address?: string;
  badge?: string;
  name?: string;
  amount?: string;
  vouched?: boolean;
};

export type AomiReplyFact = {
  entity?: string;
  chip?: AomiReplyChip;
};

export type AomiReplyReferences = Record<string, AomiReplyFact | null | undefined>;

const AOMI_ORIGIN = "https://aomi.chat";

export function aomiIconUrl(icon?: string | null): string | null {
  if (!icon) return null;
  if (icon.startsWith("token:") && icon !== "token:generic") {
    const id = icon.slice("token:".length);
    if (/^[a-zA-Z0-9._-]+$/.test(id)) return `${AOMI_ORIGIN}/api/tokens/${id}/icon`;
  }
  if (icon.startsWith("package:")) {
    const id = icon.slice("package:".length);
    if (/^[a-z0-9][a-z0-9_./-]{0,80}$/i.test(id)) {
      return `${AOMI_ORIGIN}/api/packages/${encodeURIComponent(id)}/icon`;
    }
  }
  return null;
}

export function factForReference(
  id: string,
  references: AomiReplyReferences | undefined
): AomiReplyFact | undefined {
  if (!references) return undefined;
  if (references[id]) return references[id] ?? undefined;
  if (id.startsWith("out:")) return undefined;
  for (const fact of Object.values(references)) {
    if (fact?.entity === id) return fact;
  }
  return undefined;
}

export function labelForReference(id: string, fact: AomiReplyFact | undefined): string {
  const chip = fact?.chip;
  if (chip?.label) return chip.label;
  if (chip?.symbol) return chip.symbol;
  const colon = id.indexOf(":");
  const kind = colon > 0 ? id.slice(0, colon) : "";
  const value = colon > 0 ? id.slice(colon + 1) : id;
  if (kind === "asset") return value.toUpperCase();
  if (kind === "wallet") return "Wallet";
  if (kind === "chain") return value.replace(/^eip155:/, "chain ").replace(/^solana:/, "Solana ");
  if (kind === "package") return value.split("/").pop() || value;
  if (kind === "out") return "";
  return value;
}

/** Drop a reference the stream has not finished writing yet. */
export function hideOpenReference(text: string): string {
  const open = text.lastIndexOf("{{");
  if (open < 0) return text;
  if (text.indexOf("}}", open) >= 0) return text;
  return text.slice(0, open);
}
