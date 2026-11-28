import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { workshopFileType, type WorkshopFile } from "../documents/workshop-files";
import {
  parseWorkshopJobSpec,
  WORKSHOP_JOB_MAX_DOCUMENTS,
  WORKSHOP_JOB_MAX_INPUT_BYTES,
  WORKSHOP_JOB_MAX_PAIRS,
  WORKSHOP_JOB_MAX_REQUESTS,
  type WorkshopJob,
  type WorkshopJobError,
  type WorkshopJobSpec,
} from "../documents/workshop-jobs";
import { createWorkshopJob, listWorkshopJobs, workshopJobResultUrl } from "./admin-workshop-jobs-api";

const DEFAULT_RECOGNITION_BUDGET = 5;
const POLL_DELAY_MS = 5_000;
const POLL_LIMIT = 30;

const smallButton = "rounded-xl border border-neutral-300 bg-white px-3 py-2 text-sm font-medium hover:bg-neutral-50 disabled:opacity-50";
const field = "mt-1 block w-full rounded-xl border border-neutral-300 bg-white px-3 py-2 text-sm disabled:opacity-50";

const statuses: Record<WorkshopJob["status"], { label: string; style: string }> = {
  queued: { label: "В очереди", style: "bg-neutral-100 text-neutral-800" },
  running: { label: "Выполняется", style: "bg-blue-50 text-blue-900" },
  complete: { label: "Готово", style: "bg-emerald-100 text-emerald-900" },
  review: { label: "Нужна ручная сверка", style: "bg-amber-100 text-amber-900" },
  failed: { label: "Не удалось обработать", style: "bg-red-100 text-red-900" },
};

const failures: Record<WorkshopJobError, string> = {
  input_unavailable: "Один из исходных файлов недоступен. Проверьте список загруженных файлов.",
  invalid_input: "Не удалось прочитать один из исходных файлов. Проверьте формат и целостность файла.",
  api_not_configured: "Распознавание сканов не настроено на обработчике. Можно повторить задание с выключенным OCR.",
  processing_failed: "Обработчик не смог подготовить Word-копии или общий отчёт.",
  result_too_large: "Архив превысил допустимый размер. Попробуйте разбить исходники на несколько заданий.",
  worker_interrupted: "Обработка прервалась. Перед новым запуском проверьте, работает ли обработчик.",
};

type DocumentInput = { file: WorkshopFile; kind: WorkshopJobSpec["documents"][number]["kind"]; date: string };
type ComparisonInput = { before: string; after: string };
type ComparisonMode = "compare" | "restore";
type JobsState = { jobs: WorkshopJob[]; workerConfigured: boolean; loading: boolean; error: string; polls: number };

function messageForError(reason: unknown, fallback: string): string {
  return reason instanceof Error && reason.message ? reason.message : fallback;
}

function formattedTime(value: string): string {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" });
}

function JobCard({ job }: { job: WorkshopJob }) {
  const status = statuses[job.status];
  const time = formattedTime(job.createdAt);
  const hasArchive = job.result && (job.status === "complete" || job.status === "review");
  const comparison = job.spec.comparisons.length ? `Пар для сравнения: ${job.spec.comparisons.length}`
    : job.spec.compareVersions ? "Автоматическое сравнение" : "Только восстановление";
  return (
    <li className="p-3 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="font-semibold">Задание{time ? ` от ${time}` : ""}</p>
        <span className={`rounded-full px-2 py-1 text-xs font-medium ${status.style}`}>{status.label}</span>
      </div>
      <p className="mt-1 text-xs text-neutral-600">
        Документов: {job.spec.documents.length} · {comparison} · {job.spec.recognition === "openai" ? "OCR включено" : "Без OCR"}
      </p>
      {job.status === "queued" && <p className="mt-2 text-xs text-neutral-600">Задание ожидает запуска обработчиком. Вкладку можно закрыть.</p>}
      {job.status === "failed" && <p className="mt-2 text-xs text-red-800">{job.error ? failures[job.error] : "Архив не создан. Проверьте исходные файлы и настройки обработчика перед новым запуском."}</p>}
      {job.status === "review" && <p className="mt-2 text-xs text-amber-900">Перед использованием сверяйте отмеченные места с оригиналами. Правовой статус не проверен.</p>}
      {hasArchive && job.result && (
        <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1">
          <a className="font-semibold text-blue-700 underline" href={workshopJobResultUrl(job.id)}>Скачать ZIP с документами и отчётом</a>
          <p className="text-xs text-neutral-600">
            Файлов в ZIP: {job.result.files} · Фрагментов для сверки: {job.result.reviewPages} · Запросов OCR: {job.result.requestsAttempted}
          </p>
        </div>
      )}
    </li>
  );
}

export default function AdminWorkshopJobs({ files, filesUnavailable = false, moreFiles = false }: {
  files: WorkshopFile[];
  filesUnavailable?: boolean;
  moreFiles?: boolean;
}) {
  const [selected, setSelected] = useState<DocumentInput[]>([]);
  const [fileChoice, setFileChoice] = useState("");
  const [pairs, setPairs] = useState<ComparisonInput[]>([]);
  const [comparisonMode, setComparisonMode] = useState<ComparisonMode>("compare");
  const [before, setBefore] = useState("");
  const [after, setAfter] = useState("");
  const [useOcr, setUseOcr] = useState(false);
  const [budget, setBudget] = useState(String(DEFAULT_RECOGNITION_BUDGET));
  const [creating, setCreating] = useState(false);
  const [submitError, setSubmitError] = useState("");
  const [notice, setNotice] = useState("");
  const [list, setList] = useState<JobsState>({ jobs: [], workerConfigured: false, loading: true, error: "", polls: 0 });
  const mounted = useRef(false);
  const requestId = useRef(0);
  const submitting = useRef(false);

  useEffect(() => {
    mounted.current = true;
    const request = ++requestId.current;
    listWorkshopJobs().then((result) => {
      if (mounted.current && request === requestId.current) setList({ ...result, loading: false, error: "", polls: 0 });
    }, (reason: unknown) => {
      if (mounted.current && request === requestId.current) {
        setList((current) => ({ ...current, loading: false, error: messageForError(reason, "Не удалось загрузить задания.") }));
      }
    });
    return () => { mounted.current = false; };
  }, []);

  const refreshJobs = useCallback(async (automatic: boolean) => {
    const request = ++requestId.current;
    setList((current) => ({ ...current, loading: true, error: "", polls: automatic ? current.polls + 1 : 0 }));
    try {
      const result = await listWorkshopJobs();
      if (mounted.current && request === requestId.current) setList((current) => ({ ...current, ...result, loading: false }));
    } catch (reason) {
      if (mounted.current && request === requestId.current) {
        setList((current) => ({ ...current, loading: false, error: messageForError(reason, "Не удалось обновить задания.") }));
      }
    }
  }, []);

  const hasActiveJobs = list.jobs.some((job) => job.status === "queued" || job.status === "running");
  const shouldPoll = hasActiveJobs && list.workerConfigured && !list.loading && !list.error && !creating && list.polls < POLL_LIMIT;
  useEffect(() => {
    if (!shouldPoll) return;
    const timer = window.setTimeout(() => { void refreshJobs(true); }, POLL_DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [shouldPoll, refreshJobs, list.polls]);

  const available = files.filter((file) => !selected.some((item) => item.file.path === file.path));
  const selectableFile = available.find((file) => file.path === fileChoice);
  const selectedBefore = selected.find((item) => item.file.path === before && item.kind === "revision");
  const selectedAfter = selected.find((item) => item.file.path === after && after !== before);
  const canAddPair = selectedBefore && selectedAfter && pairs.length < WORKSHOP_JOB_MAX_PAIRS && !pairs.some((pair) => pair.before === before && pair.after === after);
  const canCompareVersions = selected.length >= 2;
  const compareVersions = canCompareVersions && comparisonMode === "compare";
  const canUseOcr = selected.some(({ file }) => workshopFileType(file.name) !== null);
  const ocrEnabled = canUseOcr && useOcr;
  const selectedBytes = selected.reduce((total, item) => total + item.file.size, 0);
  const overSizeLimit = selectedBytes > WORKSHOP_JOB_MAX_INPUT_BYTES;
  const numericBudget = Number(budget);
  const validBudget = !ocrEnabled || (Number.isInteger(numericBudget) && numericBudget >= 1 && numericBudget <= WORKSHOP_JOB_MAX_REQUESTS);
  const canSubmit = Boolean(selected.length && !overSizeLimit && validBudget && list.workerConfigured && !list.loading && !list.error && !filesUnavailable && !creating);

  function addFile() {
    if (!selectableFile || selected.length >= WORKSHOP_JOB_MAX_DOCUMENTS) return;
    setSelected((current) => [...current, { file: selectableFile, kind: "revision", date: "" }]);
    setFileChoice("");
    setNotice("");
  }

  function removeFile(path: string) {
    if (!selected.some(({ file }) => file.path !== path && workshopFileType(file.name) !== null)) setUseOcr(false);
    if (selected.length <= 2) setComparisonMode("compare");
    setSelected((current) => current.filter((item) => item.file.path !== path));
    setPairs((current) => current.filter((pair) => pair.before !== path && pair.after !== path));
    if (before === path) setBefore("");
    if (after === path) setAfter("");
  }

  function setKind(path: string, kind: DocumentInput["kind"]) {
    setSelected((current) => current.map((item) => item.file.path === path ? { ...item, kind } : item));
    if (kind === "amendment") {
      if (pairs.some((pair) => pair.before === path)) setNotice("Пары с этим документом в качестве базовой редакции удалены: поправки не могут быть базой сравнения.");
      setPairs((current) => current.filter((pair) => pair.before !== path));
      if (before === path) setBefore("");
    }
  }

  async function submitJob(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSubmit || submitting.current) return;
    const spec = parseWorkshopJobSpec({
      documents: selected.map((item) => ({ path: item.file.path, kind: item.kind, documentDate: item.date || null })),
      comparisons: compareVersions ? pairs.map((pair) => ({ ...pair, mode: selected.find((item) => item.file.path === pair.after)?.kind ?? "revision" })) : [],
      compareVersions,
      recognition: ocrEnabled ? "openai" : "local",
      maxRequests: ocrEnabled ? numericBudget : 0,
    });
    if (!spec) {
      setSubmitError("Проверьте выбранные файлы, даты и пары сравнения.");
      return;
    }
    submitting.current = true;
    setCreating(true);
    setNotice("");
    setSubmitError("");
    try {
      const job = await createWorkshopJob(spec);
      if (!mounted.current) return;
      setList((current) => ({ ...current, jobs: [job, ...current.jobs.filter((item) => item.id !== job.id)], polls: 0 }));
      setSelected([]);
      setPairs([]);
      setComparisonMode("compare");
      setBefore("");
      setAfter("");
      setFileChoice("");
      setUseOcr(false);
      setBudget(String(DEFAULT_RECOGNITION_BUDGET));
      setNotice("Задание добавлено в очередь.");
    } catch (reason) {
      if (mounted.current) setSubmitError(messageForError(reason, "Не удалось добавить задание в очередь."));
    } finally {
      submitting.current = false;
      if (mounted.current) setCreating(false);
    }
  }

  return (
    <>
      <section aria-labelledby="workshop-job-heading" className="rounded-3xl border border-neutral-200 bg-white p-5 shadow-sm">
        <h3 id="workshop-job-heading" className="text-lg font-semibold">Новое задание на обработку</h3>
        <p className="mt-2 text-sm text-neutral-600">
          В ZIP будет отдельная копия Word для каждого файла и общий отчёт. При сравнении в отчёте появятся различия между связанными версиями. Правовой статус документов не проверяется, действующие маршруты не меняются.
        </p>
        {!list.workerConfigured && !list.loading && !list.error && (
          <p className="mt-3 rounded-xl bg-amber-50 p-3 text-sm text-amber-900" role="alert">
            Обработчик не настроен. Можно выбрать файлы, но запустить задание нельзя. После настройки нажмите «Обновить задания».
          </p>
        )}
        <form onSubmit={submitJob} className="mt-4 space-y-4">
          <fieldset disabled={creating} className="space-y-4">
            <div className="flex flex-wrap items-end gap-2">
              <label className="min-w-0 flex-1 text-sm font-medium">
                Файл для обработки
                <select className={field} value={selectableFile?.path ?? ""} onChange={(event) => setFileChoice(event.target.value)} disabled={!available.length || selected.length >= WORKSHOP_JOB_MAX_DOCUMENTS}>
                  <option value="">{available.length ? "Выберите загруженный файл" : "Нет доступных файлов в списке"}</option>
                  {available.map((file) => <option key={file.path} value={file.path}>{file.name}</option>)}
                </select>
              </label>
              <button type="button" className={smallButton} onClick={addFile} disabled={!selectableFile || selected.length >= WORKSHOP_JOB_MAX_DOCUMENTS}>Добавить в задание</button>
            </div>
            <p className="text-xs text-neutral-600">Выбрано {selected.length} из {WORKSHOP_JOB_MAX_DOCUMENTS}. До {WORKSHOP_JOB_MAX_INPUT_BYTES / 1_000_000} МБ на задание.{moreFiles ? " Для выбора других файлов нажмите «Показать ещё» в списке выше." : ""}</p>
            {overSizeLimit && <p className="text-sm text-red-800" role="alert">Файлы вместе превышают {WORKSHOP_JOB_MAX_INPUT_BYTES / 1_000_000} МБ. Уберите часть файлов из задания.</p>}
            {selected.length > 0 && (
              <ul className="divide-y divide-neutral-200 rounded-2xl border border-neutral-200">
                {selected.map(({ file, kind, date }) => (
                  <li key={file.path} className="space-y-2 p-3 text-sm">
                    <div className="flex items-start justify-between gap-2">
                      <p className="min-w-0 break-words font-semibold">{file.name}</p>
                      <button type="button" className={smallButton} aria-label={`Убрать ${file.name} из задания`} onClick={() => removeFile(file.path)}>Убрать</button>
                    </div>
                    <div className="grid gap-2 sm:grid-cols-2">
                      <label>Тип документа<select className={field} aria-label={`Тип документа ${file.name}`} value={kind} onChange={(event) => setKind(file.path, event.target.value === "amendment" ? "amendment" : "revision")}>
                        <option value="revision">Полная редакция</option>
                        <option value="amendment">Отдельный акт с поправками</option>
                      </select></label>
                      <label>Дата для справки (необязательно)<input type="date" className={field} aria-label={`Дата для справки ${file.name}`} value={date} onChange={(event) => {
                        const value = event.target.value;
                        setSelected((current) => current.map((item) => item.file.path === file.path ? { ...item, date: value } : item));
                      }} /></label>
                    </div>
                  </li>
                ))}
              </ul>
            )}
            <fieldset className="space-y-2 rounded-2xl border border-neutral-200 p-3">
              <legend className="px-1 text-sm font-semibold">Сравнение версий</legend>
              <p className="text-xs text-neutral-600">Сравнение выполняется локально. Для сканов можно включить OCR, чтобы прочитать реквизиты.</p>
              {!canCompareVersions ? (
                <p className="text-xs text-neutral-600">Выберите не менее двух файлов, чтобы сравнить версии. Один файл можно восстановить без сравнения.</p>
              ) : (
                <div className="space-y-2">
                  <label className="flex items-start gap-2 text-sm">
                    <input type="radio" name="workshop-comparison-mode" className="mt-1" checked={comparisonMode === "compare"} onChange={() => setComparisonMode("compare")} />
                    Сравнить редакции
                  </label>
                  {compareVersions && <p className="text-xs text-neutral-600">Связь и порядок версий определяются по номерам, датам и ссылкам внутри документов, а не по именам файлов. Если данных не хватит, отчёт объяснит причину и предложит уточнить пары вручную.</p>}
                  <label className="flex items-start gap-2 text-sm">
                    <input type="radio" name="workshop-comparison-mode" className="mt-1" checked={comparisonMode === "restore"} onChange={() => setComparisonMode("restore")} />
                    Только восстановление
                  </label>
                </div>
              )}
            </fieldset>
            {compareVersions && (
              <details className="space-y-2 rounded-2xl border border-neutral-200 p-3">
                <summary className="cursor-pointer text-sm font-semibold">Уточнить пары вручную{pairs.length > 0 ? ` (${pairs.length})` : ""}</summary>
                <p className="text-xs text-neutral-600">Необязательно. Если добавите пары, будут сравнены только они. Без добавленных пар система ищет связанные версии автоматически.</p>
                {!selected.some(({ kind }) => kind === "revision") && <p className="text-xs text-neutral-600">В поле «До» нужна полная редакция. Нельзя взять отдельный акт с поправками за основу.</p>}
                <div className="grid gap-2 sm:grid-cols-2">
                  <label className="text-sm">До<select className={field} value={selectedBefore?.file.path ?? ""} onChange={(event) => { setBefore(event.target.value); if (event.target.value === after) setAfter(""); }}>
                    <option value="">Выберите полную редакцию</option>
                    {selected.filter((item) => item.kind === "revision").map(({ file }) => <option key={file.path} value={file.path}>{file.name}</option>)}
                  </select></label>
                  <label className="text-sm">После<select className={field} value={selectedAfter?.file.path ?? ""} onChange={(event) => setAfter(event.target.value)}>
                    <option value="">Выберите документ</option>
                    {selected.filter((item) => item.file.path !== before).map(({ file }) => <option key={file.path} value={file.path}>{file.name}</option>)}
                  </select></label>
                </div>
                <button type="button" className={smallButton} disabled={!canAddPair} onClick={() => {
                  if (!canAddPair) return;
                  setPairs((current) => [...current, { before, after }]);
                  setBefore("");
                  setAfter("");
                }}>Добавить пару</button>
                {pairs.length > 0 && (
                  <ul className="divide-y divide-neutral-200 text-sm">
                    {pairs.map((pair, index) => {
                      const original = selected.find((item) => item.file.path === pair.before);
                      const edition = selected.find((item) => item.file.path === pair.after);
                      return <li key={`${pair.before}:${pair.after}`} className="flex items-start justify-between gap-2 py-2">
                        <div className="min-w-0 break-words">
                          <p>{original?.file.name} → {edition?.file.name}</p>
                          <p className="text-xs text-neutral-600">{edition?.kind === "amendment" ? "Акт с поправками" : "Сравнение редакций"}</p>
                        </div>
                        <button type="button" className={smallButton} aria-label={`Убрать пару ${index + 1}`} onClick={() => setPairs((current) => current.filter((_, i) => i !== index))}>Убрать</button>
                      </li>;
                    })}
                  </ul>
                )}
              </details>
            )}
            <div className="rounded-2xl border border-neutral-200 p-3">
              <label className="flex items-start gap-2 text-sm font-medium">
                <input type="checkbox" className="mt-1" checked={ocrEnabled} disabled={!canUseOcr} onChange={(event) => setUseOcr(event.target.checked)} />
                Распознать сканы и изображения (OCR)
              </label>
              <p className="mt-1 text-xs text-neutral-600">Подходит для сканов PDF и изображений в DOCX. Без OCR используется доступный текст, а изображения сохраняются для сверки.</p>
              {ocrEnabled && (
                <div className="mt-3 space-y-2">
                  <p className="text-xs text-amber-900">Во внешний OpenAI API отправляются только страницы и изображения, отобранные для распознавания. Запросы могут расходовать кредиты. Не используйте данные пациентов и закрытые документы. Сравнение выполняется локально.</p>
                  <label className="block max-w-64 text-sm">Лимит запросов на задание<input type="number" className={field} min="1" max={WORKSHOP_JOB_MAX_REQUESTS} step="1" required value={budget} onChange={(event) => setBudget(event.target.value)} /></label>
                </div>
              )}
            </div>
          </fieldset>
          {notice && <p className="text-sm text-neutral-700" role="status">{notice}</p>}
          {submitError && <p className="text-sm text-red-800" role="alert">{submitError}</p>}
          <button type="submit" disabled={!canSubmit} className="rounded-xl bg-neutral-900 px-4 py-2 text-sm font-semibold text-white disabled:opacity-50">
            {creating ? "Добавление задания…" : "Запустить обработку"}
          </button>
        </form>
      </section>

      <section aria-labelledby="workshop-jobs-heading" className="rounded-3xl border border-neutral-200 bg-white p-5 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 id="workshop-jobs-heading" className="text-lg font-semibold">Задания и результаты</h3>
          <button type="button" className={smallButton} disabled={list.loading || creating} onClick={() => void refreshJobs(false)}>Обновить задания</button>
        </div>
        {list.error && <p role="alert" className="mt-3 text-sm text-red-800">{list.error}</p>}
        {list.loading && !list.jobs.length && <p className="mt-3 text-sm text-neutral-600">Загрузка заданий…</p>}
        {!list.loading && !list.error && !list.jobs.length && <p className="mt-3 text-sm text-neutral-600">Заданий пока нет.</p>}
        {hasActiveJobs && list.polls >= POLL_LIMIT && <p className="mt-3 text-xs text-neutral-600">Автообновление приостановлено. Чтобы проверить статус, нажмите «Обновить задания».</p>}
        {list.jobs.length > 0 && <ul aria-live="polite" className="mt-3 divide-y divide-neutral-200 rounded-2xl border border-neutral-200">
          {list.jobs.map((job) => <JobCard key={job.id} job={job} />)}
        </ul>}
      </section>
    </>
  );
}
