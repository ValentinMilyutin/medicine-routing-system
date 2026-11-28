import { useEffect, useRef, useState, type FormEvent } from "react";
import {
  WORKSHOP_MAX_FILE_BYTES,
  workshopFileType,
  type WorkshopFile,
} from "../documents/workshop-files";
import {
  listWorkshopFiles,
  uploadWorkshopFile,
  workshopDownloadUrl,
  WorkshopApiError,
} from "./admin-workshop-api";
import AdminWorkshopJobs from "./AdminWorkshopJobs";

const MAX_SELECTION = 10;
const fileInputId = "workshop-file-input";
const shortButton = "rounded-xl border border-neutral-300 bg-white px-3 py-2 text-sm font-medium hover:bg-neutral-50 disabled:opacity-50";

type SelectedFile = {
  id: number;
  file: File;
  state: "ready" | "uploading" | "uploaded" | "error";
  message?: string;
};

type WorkshopListingState = {
  files: WorkshopFile[];
  cursor: string | null;
  loading: boolean;
  error: string;
};

function forbiddenReason(reason: unknown): string {
  if (!(reason instanceof WorkshopApiError)) return "";
  if (reason.code === "workshop_not_configured") {
    return "Закрытое хранилище не подключено. Загрузка и скачивание пока недоступны.";
  }
  if (reason.code === "unauthorized") return "Сессия администратора завершена. Войдите повторно.";
  return "";
}

function errorMessage(reason: unknown, fallback: string): string {
  return forbiddenReason(reason) || (reason instanceof Error && reason.message ? reason.message : fallback);
}

function displaySize(bytes: number): string {
  if (bytes < 1_000) return `${bytes} Б`;
  if (bytes < 1_000_000) return `${Math.ceil(bytes / 1_000)} КБ`;
  return `${(bytes / 1_000_000).toLocaleString("ru-RU", { maximumFractionDigits: 2 })} МБ`;
}

function displayDate(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" });
}

export default function AdminDocumentWorkshop() {
  const [selected, setSelected] = useState<SelectedFile[]>([]);
  const [selectionWarnings, setSelectionWarnings] = useState<string[]>([]);
  const [uploading, setUploading] = useState(false);
  const [uploadBlocked, setUploadBlocked] = useState("");
  const [list, setList] = useState<WorkshopListingState>({ files: [], cursor: null, loading: true, error: "" });
  const nextId = useRef(0);
  const mounted = useRef(false);
  const listRequest = useRef(0);
  const uploadInProgress = useRef(false);

  useEffect(() => {
    mounted.current = true;
    const request = ++listRequest.current;
    listWorkshopFiles().then(({ files, cursor }) => {
      if (!mounted.current || listRequest.current !== request) return;
      setList({ files, cursor, loading: false, error: "" });
    }, (reason: unknown) => {
      if (!mounted.current || listRequest.current !== request) return;
      setList({ files: [], cursor: null, loading: false, error: errorMessage(reason, "Не удалось получить список файлов.") });
    });
    return () => {
      mounted.current = false;
    };
  }, []);

  async function refreshList(cursor?: string) {
    const request = ++listRequest.current;
    setList((current) => ({ ...current, loading: true, error: "" }));
    try {
      const result = await listWorkshopFiles(cursor);
      if (!mounted.current || listRequest.current !== request) return;
      setUploadBlocked("");
      setList((current) => ({
        files: cursor ? [...new Map([...current.files, ...result.files].map((file) => [file.path, file])).values()] : result.files,
        cursor: result.cursor,
        loading: false,
        error: "",
      }));
    } catch (reason) {
      if (!mounted.current || listRequest.current !== request) return;
      setList((current) => ({ ...current, loading: false, error: errorMessage(reason, "Не удалось получить список файлов.") }));
    }
  }

  function selectFiles(files: FileList | null) {
    if (!files || uploadInProgress.current) return;
    const warnings: string[] = [];
    const additions: SelectedFile[] = [];
    for (const file of Array.from(files)) {
      if (!workshopFileType(file.name)) {
        warnings.push(`${file.name}: допустимы только PDF и DOCX.`);
        continue;
      }
      if (file.size === 0 || file.size > WORKSHOP_MAX_FILE_BYTES) {
        warnings.push(`${file.name}: файл должен быть непустым и не больше 25 МБ.`);
        continue;
      }
      if (selected.length + additions.length === MAX_SELECTION) {
        warnings.push(`В списке может быть не больше ${MAX_SELECTION} файлов. Остальные файлы не добавлены.`);
        break;
      }
      additions.push({ id: nextId.current++, file, state: "ready" });
    }
    setSelectionWarnings(warnings);
    if (additions.length) setSelected((current) => [...current, ...additions]);
  }

  const pending = selected.filter(({ state }) => state === "ready" || state === "error");
  const blockedMessage = uploadBlocked || list.error;
  const blocked = Boolean(blockedMessage);

  async function uploadSelected(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!pending.length || list.loading || blocked || uploadInProgress.current) return;
    uploadInProgress.current = true;
    setUploading(true);
    let refreshNeeded = false;
    let stop = false;
    try {
      for (const item of pending) {
        if (!mounted.current) break;
        setSelected((current) => current.map((entry) => entry.id === item.id
          ? { ...entry, state: "uploading", message: undefined }
          : entry));
        try {
          await uploadWorkshopFile(item.file);
          if (!mounted.current) break;
          refreshNeeded = true;
          setSelected((current) => current.map((entry) => entry.id === item.id
            ? { ...entry, state: "uploaded" }
            : entry));
        } catch (reason) {
          if (!mounted.current) break;
          const message = errorMessage(reason, "Не удалось загрузить файл.");
          setSelected((current) => current.map((entry) => entry.id === item.id
            ? { ...entry, state: "error", message }
            : entry));
          const forbidden = forbiddenReason(reason);
          if (forbidden) {
            setUploadBlocked(forbidden);
            stop = true;
            break;
          }
        }
      }
      if (mounted.current && refreshNeeded && !stop) await refreshList();
    } finally {
      uploadInProgress.current = false;
      if (mounted.current) setUploading(false);
    }
  }

  return (
    <div className="space-y-4">
      <section aria-labelledby="workshop-heading" className="rounded-3xl border border-neutral-200 bg-white p-5 shadow-sm">
        <h2 id="workshop-heading" className="text-xl font-bold">Документы для обработки</h2>
        <p className="mt-2 text-sm text-neutral-600">
          Загрузите опубликованные приказы и приложения в PDF или DOCX. Не загружайте сведения о пациентах и другие закрытые документы.
        </p>
        <p className="mt-2 text-sm text-neutral-600">
          Файлы сохраняются отдельно от архива и доступны только администраторам. Загрузка сама по себе не запускает ни распознавание, ни сравнение документов.
        </p>
        {blockedMessage && <p role="alert" className="mt-3 rounded-xl bg-red-50 p-3 text-sm text-red-800">{blockedMessage}</p>}
        <form onSubmit={uploadSelected} className="mt-5 space-y-4">
          <div>
            <label htmlFor={fileInputId} className="block text-sm font-semibold">Выбрать PDF или DOCX</label>
            <p id="workshop-file-rules" className="mt-1 text-xs text-neutral-600">До {MAX_SELECTION} файлов в списке, до 25 МБ каждый.</p>
            <input
              id={fileInputId}
              type="file"
              multiple
              accept=".pdf,.docx,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document"
              aria-describedby="workshop-file-rules"
              disabled={uploading || list.loading || blocked}
              className="mt-2 block w-full text-sm text-neutral-700 file:mr-3 file:rounded-xl file:border file:border-neutral-300 file:bg-white file:px-3 file:py-2 file:font-medium disabled:opacity-50"
              onChange={(event) => {
                selectFiles(event.currentTarget.files);
                event.currentTarget.value = "";
              }}
            />
          </div>
          {selectionWarnings.length > 0 && (
            <ul role="alert" className="list-disc space-y-1 rounded-xl bg-amber-50 p-3 pl-7 text-sm text-amber-900">
              {selectionWarnings.map((warning, index) => <li key={index}>{warning}</li>)}
            </ul>
          )}
          {selected.length > 0 && (
            <div>
              <h3 className="text-sm font-semibold">Выбранные файлы</h3>
              <ul className="mt-2 divide-y divide-neutral-200 rounded-2xl border border-neutral-200">
                {selected.map(({ id, file, state, message }) => (
                  <li key={id} className="flex items-start justify-between gap-3 p-3 text-sm">
                    <div className="min-w-0">
                      <p className="break-words font-medium">{file.name}</p>
                      <p className="mt-1 text-xs text-neutral-600">{displaySize(file.size)}</p>
                      <p aria-live="polite" className={`mt-1 break-words ${state === "error" ? "text-red-800" : state === "uploaded" ? "text-emerald-800" : "text-neutral-600"}`}>
                        {state === "error" ? message : state === "uploaded" ? "Загружен" : state === "uploading" ? "Загружается…" : "Ожидает загрузки"}
                      </p>
                    </div>
                    <button
                      type="button"
                      aria-label={`Убрать ${file.name} из списка`}
                      disabled={uploading}
                      className={shortButton}
                      onClick={() => setSelected((current) => current.filter((file) => file.id !== id))}
                    >Убрать</button>
                  </li>
                ))}
              </ul>
              {selected.some(({ state }) => state === "uploaded") && <p className="mt-2 text-xs text-neutral-600">Кнопка «Убрать» очищает список выбора и не удаляет сохранённый файл.</p>}
            </div>
          )}
          <div className="flex flex-wrap items-center gap-3">
            <button type="submit" disabled={uploading || list.loading || blocked || !pending.length} className="rounded-xl bg-neutral-900 px-4 py-2 text-sm font-semibold text-white disabled:opacity-50">
              {uploading ? "Загрузка…" : "Загрузить выбранные файлы"}
            </button>
            {uploading && <p role="status" className="text-sm text-neutral-600">Не закрывайте раздел до окончания загрузки.</p>}
          </div>
        </form>
      </section>

      <section aria-labelledby="workshop-files-heading" className="rounded-3xl border border-neutral-200 bg-white p-5 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 id="workshop-files-heading" className="text-lg font-semibold">Загруженные файлы</h3>
          <button type="button" className={shortButton} disabled={list.loading || uploading} onClick={() => void refreshList()}>Обновить список</button>
        </div>
        {list.loading && <p role="status" className="mt-3 text-sm text-neutral-600">Загрузка списка…</p>}
        {!list.loading && !blocked && list.files.length === 0 && <p className="mt-3 text-sm text-neutral-600">Файлов пока нет.</p>}
        {list.files.length > 0 && !blocked && (
          <ul className="mt-3 divide-y divide-neutral-200 rounded-2xl border border-neutral-200">
            {list.files.map((file) => (
              <li key={file.path} className="flex flex-wrap items-center justify-between gap-2 p-3 text-sm">
                <div className="min-w-0">
                  <p className="break-words font-medium">{file.name}</p>
                  <p className="mt-1 text-xs text-neutral-600">{[displaySize(file.size), displayDate(file.uploadedAt)].filter(Boolean).join(" · ")}</p>
                </div>
                <a className="text-sm font-medium text-blue-700 underline" href={workshopDownloadUrl(file.path)} aria-label={`Скачать ${file.name}`}>Скачать</a>
              </li>
            ))}
          </ul>
        )}
        {list.cursor && !blocked && (
          <button type="button" className={`${shortButton} mt-3`} disabled={list.loading || uploading} onClick={() => void refreshList(list.cursor ?? undefined)}>Показать ещё</button>
        )}
      </section>
      <AdminWorkshopJobs files={blocked ? [] : list.files} filesUnavailable={blocked} moreFiles={Boolean(list.cursor)} />
    </div>
  );
}
