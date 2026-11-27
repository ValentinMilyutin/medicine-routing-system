/** The workshop is an intake area, independent from the public normative registry. */
export const WORKSHOP_PREFIX = "workshop/";
export const WORKSHOP_MAX_FILE_BYTES = 25_000_000;

type WorkshopFileType = { extension: ".pdf" | ".docx"; mimeType: string };

export type WorkshopFile = {
  path: string;
  name: string;
  size: number;
  uploadedAt: string;
};

export type WorkshopFileList = {
  files: WorkshopFile[];
  cursor: string | null;
};

const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

export function workshopFileType(name: string): WorkshopFileType | null {
  const lower = name.toLowerCase();
  if (lower.endsWith(".pdf") && lower.length > 4) {
    return { extension: ".pdf", mimeType: "application/pdf" };
  }
  if (lower.endsWith(".docx") && lower.length > 5) {
    return {
      extension: ".docx",
      mimeType: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    };
  }
  return null;
}

function acceptableName(name: string): boolean {
  return Boolean(workshopFileType(name)) && name === name.trim() &&
    new TextEncoder().encode(name).length <= 180 &&
    // Reject path separators, control chars (including bidi overrides), and Windows-invalid names.
    !/[<>:"/\\|?*\u202a-\u202e\u2066-\u2069]/u.test(name) &&
    [...name].every((char) => char.charCodeAt(0) >= 32 && char.charCodeAt(0) !== 127);
}

export function workshopPath(id: string, name: string): string | null {
  const type = workshopFileType(name);
  if (!UUID_V4.test(id) || !type || !acceptableName(name)) return null;
  const bytes = new TextEncoder().encode(name);
  if (new TextDecoder().decode(bytes) !== name) return null;
  const encoded = btoa(String.fromCharCode(...bytes))
    .replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
  return `${WORKSHOP_PREFIX}${id}/${encoded}${type.extension}`;
}

export function parseWorkshopPath(raw: unknown): { name: string; mimeType: string } | null {
  if (typeof raw !== "string" || raw.length > 600 || !raw.startsWith(WORKSHOP_PREFIX)) return null;
  const [id, encodedName, ...rest] = raw.slice(WORKSHOP_PREFIX.length).split("/");
  if (rest.length || !encodedName) return null;
  const match = /^([A-Za-z0-9_-]{1,240})\.(?:pdf|docx)$/.exec(encodedName);
  if (!match) return null;
  try {
    const decoded = atob(match[1].replaceAll("-", "+").replaceAll("_", "/"));
    const name = new TextDecoder("utf-8", { fatal: true }).decode(Uint8Array.from(decoded, (char) => char.charCodeAt(0)));
    const type = workshopFileType(name);
    return type && workshopPath(id, name) === raw ? { name, mimeType: type.mimeType } : null;
  } catch {
    return null;
  }
}
