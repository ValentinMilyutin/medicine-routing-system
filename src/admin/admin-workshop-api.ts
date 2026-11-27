import { upload } from "@vercel/blob/client";
import {
  parseWorkshopPath,
  workshopFileType,
  workshopPath,
  WORKSHOP_MAX_FILE_BYTES,
  type WorkshopFile,
  type WorkshopFileList,
} from "../documents/workshop-files";

const ENDPOINT = "/api/admin/document-workshop";

const ERROR_TEXT: Record<string, string> = {
  workshop_not_configured: "Закрытое хранилище для загрузок пока не подключено.",
  unauthorized: "Войдите в админку заново: сессия закончилась.",
  invalid_request: "Не удалось проверить сведения о файле.",
  upload_failed: "Файл не загружен. Проверьте соединение и попробуйте ещё раз.",
  list_failed: "Не удалось загрузить список файлов.",
};

export class WorkshopApiError extends Error {
  readonly code: string;

  constructor(code: string, message?: string) {
    super(message ?? (Object.hasOwn(ERROR_TEXT, code) ? ERROR_TEXT[code] : "Не удалось выполнить запрос."));
    this.name = "WorkshopApiError";
    this.code = code;
  }
}

function readFile(item: unknown): WorkshopFile | null {
  if (typeof item !== "object" || item === null || Array.isArray(item)) return null;
  const { path, name, size, uploadedAt } = item as Record<string, unknown>;
  const parsed = parseWorkshopPath(path);
  if (!parsed || typeof path !== "string" || name !== parsed.name || typeof size !== "number" ||
      !Number.isInteger(size) || size < 1 || size > WORKSHOP_MAX_FILE_BYTES ||
      typeof uploadedAt !== "string" || !Number.isFinite(Date.parse(uploadedAt))) return null;
  return { path, name, size, uploadedAt };
}

export async function listWorkshopFiles(cursor?: string): Promise<WorkshopFileList> {
  let response: Response;
  try {
    const search = cursor ? `?${new URLSearchParams({ cursor })}` : "";
    response = await fetch(`${ENDPOINT}${search}`, { credentials: "same-origin", cache: "no-store" });
  } catch {
    throw new WorkshopApiError("list_failed");
  }
  const result = (await response.json().catch(() => null)) as Record<string, unknown> | null;
  if (!response.ok) {
    const code = result?.error;
    if (typeof code === "string" && Object.hasOwn(ERROR_TEXT, code)) throw new WorkshopApiError(code);
    throw new WorkshopApiError(response.status === 401 ? "unauthorized" : "list_failed");
  }
  if (!Array.isArray(result?.files) || (result.cursor !== null && typeof result.cursor !== "string")) {
    throw new WorkshopApiError("list_failed");
  }
  const files = result.files.map(readFile);
  if (files.some((file) => file === null)) throw new WorkshopApiError("list_failed");
  return { files: files.filter((file) => file !== null), cursor: result.cursor };
}

export function workshopDownloadUrl(path: string): string {
  return `${ENDPOINT}?${new URLSearchParams({ file: path })}`;
}

async function assertFileHeader(file: File, extension: ".pdf" | ".docx"): Promise<void> {
  const bytes = new Uint8Array(await file.slice(0, 5).arrayBuffer());
  const signature = extension === ".pdf" ? [0x25, 0x50, 0x44, 0x46, 0x2d] : [0x50, 0x4b, 0x03, 0x04];
  if (!signature.every((byte, index) => bytes[index] === byte)) {
    throw new WorkshopApiError("invalid_request", "Содержимое файла не соответствует расширению.");
  }
}

export async function uploadWorkshopFile(file: File): Promise<void> {
  const type = workshopFileType(file.name);
  if (!type) throw new WorkshopApiError("invalid_request", "Разрешены только PDF и Word (.docx).");
  if (file.size < 1 || file.size > WORKSHOP_MAX_FILE_BYTES) {
    throw new WorkshopApiError("invalid_request", "Файл должен быть непустым и не больше 25 МБ.");
  }
  const path = workshopPath(crypto.randomUUID(), file.name);
  if (!path) throw new WorkshopApiError("invalid_request", "Сократите имя файла и уберите специальные символы.");
  await assertFileHeader(file, type.extension);
  try {
    await upload(path, file, {
      access: "private",
      contentType: type.mimeType,
      handleUploadUrl: ENDPOINT,
      multipart: file.size > 4_000_000,
    });
  } catch {
    // The SDK error can contain a storage URL or be ambiguous; never render it to the user.
    throw new WorkshopApiError("upload_failed");
  }
}
