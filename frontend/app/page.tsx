'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  ClipboardCheck,
  Crosshair,
  Eraser,
  FileText,
  FolderOpen,
  ImageUp,
  Loader2,
  Keyboard,
  Lock,
  Play,
  RefreshCw,
  RotateCcw,
  Search,
  Settings,
  Trash2,
  X,
  XCircle,
  Timer,
} from 'lucide-react';
import { apiJson, apiUrl, postJson } from '@/lib/api';
import type {
  ActiveCameras,
  CameraDevice,
  CameraRole,
  CodeResult,
  DetectionParams,
  DevicesResponse,
  EndStatus,
  HerculesConfig,
  HerculesEventResult,
  HerculesStatus,
  InspectionResult,
  ReportRecord,
  ResultImageStatus,
  ROI,
  RoiConfig,
  SaveState,
  RecheckInfo,
  StationMode,
  StartupStatus,
  Tab,
  ThreadResult,
} from '@/lib/types';
import {
  FeedOverlay,
  FeedStage,
  FeedToolbar,
  ReportPdfLink,
  SaveButton,
  SidePanel,
  StatusIcon,
  SuccessDialog,
  getRoiDisplay,
  type FeedOverlayMode,
} from '@/components/station';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Badge } from '@/components/ui/badge';
import { Label } from '@/components/ui/label';
import { Switch } from '@/components/ui/switch';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';

const ROLES: CameraRole[] = ['code', 'thread'];

const ROLE_META: Record<CameraRole, { chip: string; short: string; roiLabel: string; upload: string }> = {
  code: { chip: '01 · 2D CODE CAMERA', short: '2D Code', roiLabel: '2D Code ROI', upload: '2D code image' },
  thread: { chip: '02 · THREAD CAMERA', short: 'Thread', roiLabel: 'Thread ROI', upload: 'Thread image' },
};

type ParamField = { key: keyof DetectionParams; label: string; step: number; integer: boolean; help: string };

const DETECTION_FIELDS: ParamField[] = [
  {
    key: 'min_ridge_area',
    label: 'Min thread-ridge area (px²)',
    step: 1000,
    integer: true,
    help: 'Area of detected thread ridges needed for PRESENT. Raise to be stricter; far/blurred views fall below it.',
  },
  {
    key: 'min_ridge_band_px',
    label: 'Min ridge band depth (px)',
    step: 5,
    integer: true,
    help: 'Radial depth of the thread zone. Small when the borescope is too far from the hole.',
  },
  {
    key: 'min_purity',
    label: 'Min ridge purity (0–1)',
    step: 0.01,
    integer: false,
    help: 'Share of fine texture that is thread-ordered. Plain bores, scratches and skin score low.',
  },
  {
    key: 'min_ridge_density',
    label: 'Min ridge density (0–1)',
    step: 0.01,
    integer: false,
    help: 'How densely thread crests fill the ring zone. A part face seen from outside, fixtures or a room stay below.',
  },
  {
    key: 'min_classifier_margin',
    label: 'Min classifier margin',
    step: 0.05,
    integer: false,
    help: 'Classifier margin needed for PRESENT. Raise to be stricter.',
  },
  {
    key: 'max_novelty',
    label: 'Max novelty',
    step: 0.1,
    integer: false,
    help: 'Rejects views unlike the training bores (hand, obstruction, wrong scene) as NOT VISIBLE. Lower = stricter.',
  },
];

const EMPTY_PARAMS: DetectionParams = {
  min_ridge_area: 0,
  min_ridge_band_px: 0,
  min_purity: 0,
  min_ridge_density: 0,
  min_classifier_margin: 0,
  max_novelty: 0,
};

const DEFAULT_HERCULES: HerculesConfig = {
  enabled: false,
  bind_host: '0.0.0.0',
  port: 9000,
  ready_expect: 'isready',
  ready_reply: 'readyyes',
  not_ready_reply: 'readyno',
  scan_expect: 'scanjobno',
  scan_fail_reply: 'noread',
  thread_expect: 'threadpresence',
  thread_ok_reply: 'threadok',
  thread_nok_reply: 'threadnok',
  error_reply: 'error',
};

type HerculesStringKey = Exclude<keyof HerculesConfig, 'enabled' | 'bind_host' | 'port'>;

const HERCULES_FIELDS: { key: HerculesStringKey; label: string; help?: string }[] = [
  { key: 'ready_expect', label: 'Expect (ready check)' },
  { key: 'ready_reply', label: 'Reply when ready', help: 'Sent only when both cameras are live.' },
  { key: 'not_ready_reply', label: 'Reply when not ready' },
  { key: 'scan_expect', label: 'Expect (scan job)' },
  {
    key: 'scan_fail_reply',
    label: 'Reply when 2D code not read',
    help: 'On success the reply is the decoded 2D number itself.',
  },
  { key: 'thread_expect', label: 'Expect (thread check)' },
  { key: 'thread_ok_reply', label: 'Reply thread OK' },
  { key: 'thread_nok_reply', label: 'Reply thread NOT OK' },
  { key: 'error_reply', label: 'Reply on error' },
];

const REPORT_STRUCTURE = '<folder>\\YYYY\\MM\\DD\\GO|NO_GO\\<part>_<HHMMSS>.pdf';

const NOT_VISIBLE_HINT = 'Thread not visible — move the camera closer / remove obstruction';

/** What the results panel / feeds display: a full CHECK result or a partial Hercules scan. */
type ResultView = {
  code: CodeResult | null;
  thread: ThreadResult | null;
  decoded_number: string | null;
  overall: 'GO' | 'NO_GO' | null;
  timestamp: string | null;
  report_url: string | null;
  report_id: string | null;
  code_image: string | null;
  thread_image: string | null;
  elapsed_ms: number | null;
  attempt: number;
  recheck: boolean;
  recheck_pending: boolean;
  result_images: InspectionResult['result_images'];
};

function viewFromResult(r: InspectionResult | HerculesEventResult, partialScan = false): ResultView {
  return {
    code: r.code_result ?? null,
    thread: partialScan ? null : r.thread_result ?? null,
    decoded_number: r.decoded_number ?? r.code_result?.text ?? null,
    overall: partialScan ? null : r.overall_result ?? null,
    timestamp: r.timestamp ?? null,
    report_url: partialScan ? null : r.report_url ?? null,
    report_id: partialScan ? null : r.report_id ?? null,
    code_image: r.code_image ?? null,
    thread_image: partialScan ? null : r.thread_image ?? null,
    elapsed_ms: r.elapsed_ms ?? null,
    attempt: partialScan ? 1 : r.attempt ?? 1,
    recheck: partialScan ? false : !!r.recheck,
    recheck_pending: partialScan ? false : !!r.recheck_pending,
    result_images: partialScan ? null : r.result_images ?? null,
  };
}

/** A re-check has no code image: keep the previous one when it belongs to the same part. */
function mergeRecheckView(prev: ResultView | null, next: ResultView): ResultView {
  if (next.recheck && !next.code_image && prev?.code_image && prev.decoded_number === next.decoded_number) {
    return { ...next, code_image: prev.code_image };
  }
  return next;
}

const resultImageEntries = (view: ResultView): ResultImageStatus[] =>
  [view.result_images?.code, view.result_images?.thread].filter(Boolean) as ResultImageStatus[];

type ResultDirLive = { pending: string[]; modified?: Record<string, string>; stamp: string };

/** One line under the result: what happened to the latest JPEGs (saved, saved-as-a-copy, failed).
 *  `dir` is the live /api/result-images/directory snapshot for this part's pending entries, so the
 *  warning clears itself once the background retry puts the image on the canonical name (or stays if
 *  the viewer is still holding the file). */
function resultImagesNote(view: ResultView, dir: ResultDirLive | null): { text: string; tone: 'muted' | 'warn' | 'bad' } | null {
  const entries = resultImageEntries(view);
  if (!entries.length) return null;
  const caughtUp = (entry: ResultImageStatus): boolean => {
    if (!dir || !entry.pending || dir.pending.includes(entry.file)) return false;   // not a pending entry
    const mtime = Date.parse(dir.modified?.[entry.file] ?? '');
    const at = Date.parse(entry.saved_at ?? '');
    return Number.isFinite(mtime) && Number.isFinite(at) && mtime >= at - 1000;
  };
  const dropped = (entry: ResultImageStatus): boolean =>
    !!dir && !!entry.pending && !dir.pending.includes(entry.file) && !caughtUp(entry);   // retry gave up
  // Every camera is judged on its own: one camera catching up must never turn the note grey while the
  // other camera's file is still old or failed — that is the stale-image complaint this change is about.
  const pending: { text: string; tone: 'warn' | 'bad' }[] = [];
  const caught: string[] = [];
  for (const entry of entries) {
    if (!entry.ok) {
      if (caughtUp(entry)) { caught.push(entry.file); continue; }
      pending.push({
        text: dropped(entry)
          ? `${entry.file} could not be updated — close the viewer showing it, then run the check again`
          : `Result images could not be updated — ${entry.error ?? entry.file}`,
        tone: 'bad',
      });
    } else if (entry.error) {
      if (caughtUp(entry)) { caught.push(entry.file); continue; }
      pending.push({
        text: dropped(entry)
          ? `${entry.file} is still locked by another program — close the viewer showing it, then run the check again`
          : (entry.error ?? ''),
        tone: 'warn',
      });
    }
  }
  if (pending.length) {
    const extra = caught.length ? ` (${caught.join(', ')} caught up)` : '';
    return {
      text: pending.map((item) => item.text).join(' · ') + extra,
      tone: pending.some((item) => item.tone === 'bad') ? 'bad' : 'warn',
    };
  }
  if (caught.length) {
    return { text: `Result images updated — ${caught.join(', ')} caught up once the other program released it`, tone: 'muted' };
  }
  const stamps = entries.map((entry) => entry.saved_at?.slice(11, 19)).filter(Boolean) as string[];
  return { text: stamps.length ? `Result images updated at ${stamps[stamps.length - 1]}` : 'Result images not saved',
           tone: 'muted' };
}

/** Pending re-check derived from a result, until the next /api/station/mode poll confirms it. */
function recheckFromResult(r: InspectionResult | HerculesEventResult): RecheckInfo | null {
  if (!r.recheck_pending || !r.decoded_number) return null;
  return {
    part: r.decoded_number,
    source: /job number/i.test(r.code_result?.format ?? '') ? 'job' : '2d',
    attempts: r.attempt ?? 1,
    last_state: r.thread_result?.state ?? 'ERROR',
    since: r.timestamp ?? null,
  };
}

function recheckStateLabel(state: string | null | undefined): string {
  if (state === 'ABSENT') return 'Thread ABSENT';
  if (state === 'NOT_VISIBLE') return 'Thread NOT VISIBLE';
  if (state === 'ERROR') return 'Thread camera error';
  return state ? `Thread ${state}` : 'Thread NOK';
}

/** Short state for the re-check chip. */
function recheckStateShort(state: string | null | undefined): string {
  if (state === 'NOT_VISIBLE') return 'NOT VISIBLE';
  if (state === 'ERROR') return 'CAMERA ERROR';
  return state || 'NOK';
}

/** Overlay subline: NO-GO reason, attempt number, re-check hint. */
function overlayDetail(v: ResultView): string | null {
  const parts: string[] = [];
  const reason = noGoReason(v);
  if (reason) parts.push(reason);
  if (v.overall && v.attempt > 1) parts.push(`Attempt ${v.attempt}`);
  if (v.recheck_pending) parts.push('Re-check available');
  return parts.join(' · ') || null;
}

function formatElapsed(ms: number): string {
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(2)} s`;
}

function formatTimestamp(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString();
}

function threadStateLabel(state: string | null | undefined): string {
  if (!state) return '—';
  return state === 'NOT_VISIBLE' ? 'NOT VISIBLE' : state;
}

function noGoReason(v: ResultView): string | null {
  if (v.overall !== 'NO_GO') return null;
  const parts: string[] = [];
  if (v.code && !v.code.passed) parts.push('2D code not read');
  if (v.thread?.state === 'NOT_VISIBLE') parts.push('Thread not visible');
  else if (v.thread?.state === 'ABSENT') parts.push('Thread absent');
  return parts.join(' · ') || null;
}

/** Result produced in bypass mode (job number typed by the operator, not decoded). */
function isManualJob(v: ResultView): boolean {
  return /job number/i.test(v.code?.format ?? '');
}

function statusFor(busy: boolean, part: { passed: boolean } | null | undefined): EndStatus {
  if (busy) return 'processing';
  if (!part) return 'idle';
  return part.passed ? 'pass' : 'fail';
}

function isTypingTarget(el: EventTarget | null): boolean {
  if (!(el instanceof HTMLElement)) return false;
  const tag = el.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || tag === 'BUTTON' || el.isContentEditable;
}

export default function Home() {
  const [activeTab, setActiveTab] = useState<Tab>('inspection');

  // Server-side cameras
  const [devices, setDevices] = useState<CameraDevice[]>([]);
  const [activeCams, setActiveCams] = useState<ActiveCameras>({ code: null, thread: null });
  const [streamEpoch, setStreamEpoch] = useState<Record<CameraRole, number>>({ code: 0, thread: 0 });
  const [cameraBusy, setCameraBusy] = useState<CameraRole | null>(null);
  const [frameSaveBusy, setFrameSaveBusy] = useState<CameraRole | null>(null);
  const [savedFrame, setSavedFrame] = useState<{ role: CameraRole; path: string } | null>(null);
  const [notice, setNotice] = useState('');

  // LIVE inspection (manual CHECK or Hercules)
  const [operator, setOperator] = useState('');
  const [liveView, setLiveView] = useState<ResultView | null>(null);
  const [showLiveResult, setShowLiveResult] = useState(false);
  const [isInspecting, setIsInspecting] = useState(false);
  const [inspectError, setInspectError] = useState('');

  // Bypass 2D reader (persisted server-side; job number entered by the operator)
  const [bypass, setBypass] = useState(false);
  const [jobNumber, setJobNumber] = useState('');
  const [jobError, setJobError] = useState('');
  const jobInputRef = useRef<HTMLInputElement | null>(null);
  const jobTimerRef = useRef<number | null>(null);
  const lastJobEditRef = useRef(0);
  /** Last job_number seen from the server; the box re-syncs only when the server value changes. */
  const serverJobRef = useRef<string | null>(null);
  const [showBypassDialog, setShowBypassDialog] = useState(false);
  const [bypassTarget, setBypassTarget] = useState(false);
  const [bypassPassword, setBypassPassword] = useState('');
  const [bypassError, setBypassError] = useState('');
  const [bypassBusy, setBypassBusy] = useState(false);

  // Thread re-check (same part, thread only)
  const [recheck, setRecheck] = useState<RecheckInfo | null>(null);
  const [recheckBusy, setRecheckBusy] = useState(false);
  const [recheckClearBusy, setRecheckClearBusy] = useState(false);

  // SETUP → Offline test
  const [offFiles, setOffFiles] = useState<Record<CameraRole, File | null>>({ code: null, thread: null });
  const [offUrls, setOffUrls] = useState<Record<CameraRole, string | null>>({ code: null, thread: null });
  const offUrlsRef = useRef(offUrls);
  offUrlsRef.current = offUrls;
  const fileInputs = useRef<Record<CameraRole, HTMLInputElement | null>>({ code: null, thread: null });
  const [offView, setOffView] = useState<ResultView | null>(null);
  const [showOffResult, setShowOffResult] = useState(false);
  const [offBusy, setOffBusy] = useState(false);
  const [offError, setOffError] = useState('');

  // ROIs
  const [savedRois, setSavedRois] = useState<RoiConfig>({ code: null, thread: null });
  const [roiDraft, setRoiDraft] = useState<RoiConfig>({ code: null, thread: null });
  const [roiDrawMode, setRoiDrawMode] = useState<CameraRole | null>(null);
  const [roiSaveState, setRoiSaveState] = useState<SaveState>('idle');
  const [roiSaveError, setRoiSaveError] = useState('');
  const [showRoiSavedDialog, setShowRoiSavedDialog] = useState(false);

  // Detection params
  const [params, setParams] = useState<DetectionParams>(EMPTY_PARAMS);
  const [paramsSaveState, setParamsSaveState] = useState<SaveState>('idle');
  const [paramsSaveError, setParamsSaveError] = useState('');
  const [showParamsSavedDialog, setShowParamsSavedDialog] = useState(false);
  const [paramsNote, setParamsNote] = useState('');

  // Hercules
  const [herculesConfig, setHerculesConfig] = useState<HerculesConfig>(DEFAULT_HERCULES);
  const [herculesSaveState, setHerculesSaveState] = useState<SaveState>('idle');
  const [herculesSaveError, setHerculesSaveError] = useState('');
  const [herculesStatus, setHerculesStatus] = useState<HerculesStatus | null>(null);
  const lastHerculesSeqRef = useRef<number | null>(null);

  // Setup panels / reports
  const [setupLeftPanel, setSetupLeftPanel] = useState<'rois' | 'offline' | 'reports'>('rois');
  const [setupRightPanel, setSetupRightPanel] = useState<'detection' | 'hercules'>('detection');
  const [reportPart, setReportPart] = useState('');
  const [reportLookupState, setReportLookupState] = useState<'idle' | 'loading' | 'done' | 'error'>('idle');
  const [reportLookupResults, setReportLookupResults] = useState<ReportRecord[]>([]);
  const [reportLookupError, setReportLookupError] = useState('');
  const [recentReports, setRecentReports] = useState<ReportRecord[]>([]);
  const [recentState, setRecentState] = useState<'idle' | 'loading' | 'error'>('idle');
  const [recentError, setRecentError] = useState('');
  const [reportDir, setReportDir] = useState('');
  const [reportDirDefault, setReportDirDefault] = useState('');
  const [browseBusy, setBrowseBusy] = useState(false);
  const [reportDirSaveState, setReportDirSaveState] = useState<SaveState>('idle');
  const [reportDirError, setReportDirError] = useState('');
  const [showReportDirSaved, setShowReportDirSaved] = useState(false);
  const [resultDir, setResultDir] = useState('');
  const [resultDirDefault, setResultDirDefault] = useState('');
  const [resultBrowseBusy, setResultBrowseBusy] = useState(false);
  const [resultDirSaveState, setResultDirSaveState] = useState<SaveState>('idle');
  const [resultDirError, setResultDirError] = useState('');
  const [showResultDirSaved, setShowResultDirSaved] = useState(false);

  // Auth
  const [showAuthDialog, setShowAuthDialog] = useState(false);
  const [authPassword, setAuthPassword] = useState('');
  const [authError, setAuthError] = useState('');
  const [authBusy, setAuthBusy] = useState(false);
  const [showChangePassword, setShowChangePassword] = useState(false);
  const [oldPassword, setOldPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [changePasswordError, setChangePasswordError] = useState('');
  const [showPasswordChanged, setShowPasswordChanged] = useState(false);

  // ---------------------------------------------------------------- loaders
  const loadDevices = useCallback(async () => {
    try {
      const data = await apiJson<DevicesResponse>('/api/camera/devices');
      setDevices(data.devices ?? []);
      if (data.active) setActiveCams(data.active);
    } catch (e) {
      setNotice(`Camera list unavailable: ${(e as Error).message}`);
    }
  }, []);

  const loadRois = useCallback(async () => {
    try {
      const data = await apiJson<RoiConfig>('/api/config/rois');
      const rois = { code: data.code ?? null, thread: data.thread ?? null };
      setSavedRois(rois);
      setRoiDraft(rois);
    } catch (e) {
      setNotice(`Could not load ROIs: ${(e as Error).message}`);
    }
  }, []);

  const loadParams = useCallback(async () => {
    try {
      setParams(await apiJson<DetectionParams>('/api/config/detection'));
    } catch (e) {
      setParamsSaveError((e as Error).message);
    }
  }, []);

  const loadHerculesConfig = useCallback(async () => {
    try {
      setHerculesConfig({ ...DEFAULT_HERCULES, ...(await apiJson<HerculesConfig>('/api/config/hercules')) });
    } catch (e) {
      setHerculesSaveError((e as Error).message);
    }
  }, []);

  const loadRecentReports = useCallback(async () => {
    setRecentState('loading');
    setRecentError('');
    try {
      setRecentReports(await apiJson<ReportRecord[]>('/api/reports?limit=20'));
      setRecentState('idle');
    } catch (e) {
      setRecentState('error');
      setRecentError((e as Error).message);
    }
  }, []);

  useEffect(() => {
    try {
      const saved = localStorage.getItem('operatorName');
      if (saved) setOperator(saved);
    } catch {
      /* storage unavailable */
    }
    void loadDevices();
    void loadRois();
  }, [loadDevices, loadRois]);

  const loadReportDir = useCallback(async () => {
    try {
      const data = await apiJson<{ directory: string | null; default?: string | null }>('/api/report/directory');
      setReportDir(data.directory ?? '');
      setReportDirDefault(data.default ?? '');
    } catch (e) {
      setReportDirError((e as Error).message);
    }
  }, []);

  const loadResultDir = useCallback(async () => {
    try {
      const data = await apiJson<{ directory: string | null; default?: string | null }>(
        '/api/result-images/directory'
      );
      setResultDir(data.directory ?? '');
      setResultDirDefault(data.default ?? '');
    } catch (e) {
      setResultDirError((e as Error).message);
    }
  }, []);

  // A viewer holding a result file open blocks the overwrite; the server retries in the background. Poll
  // the folder listing while the shown result still says a copy is pending, so the note clears itself
  // once the canonical file catches up instead of staying on screen until the next part. The stamp keeps
  // the effect tied to one part's pending entries: a new part must never be judged on the last one's listing.
  const [resultDirLive, setResultDirLive] = useState<ResultDirLive | null>(null);
  const pendingStamp = liveView
    ? resultImageEntries(liveView)
        .filter((entry) => entry.pending)
        .map((entry) => `${entry.file}@${entry.saved_at ?? ''}`)
        .join('|')
    : '';
  useEffect(() => {
    setResultDirLive(null);
    if (!pendingStamp) return;
    const watched = pendingStamp.split('|').map((key) => key.split('@')[0]);
    let stopped = false;
    let timer: number | undefined;
    const poll = async () => {
      try {
        const data = await apiJson<{ pending?: string[]; modified?: Record<string, string> }>(
          '/api/result-images/directory'
        );
        if (stopped) return;
        const pending = data.pending ?? [];
        setResultDirLive({ pending, modified: data.modified, stamp: pendingStamp });
        // keep asking only while the server still lists one of these files as waiting for its catch-up
        if (watched.some((file) => pending.includes(file))) {
          timer = window.setTimeout(() => void poll(), 1500);
        }
      } catch {
        if (!stopped) timer = window.setTimeout(() => void poll(), 3000);
      }
    };
    void poll();
    return () => {
      stopped = true;
      if (timer) window.clearTimeout(timer);
    };
  }, [pendingStamp]);

  // Startup progress: the server answers immediately and brings the model/cameras up in the
  // background, so the operator gets a banner instead of a window that does nothing.
  const [startup, setStartup] = useState<StartupStatus | null>(null);
  useEffect(() => {
    let stopped = false;
    let timer: number | undefined;
    const poll = async () => {
      try {
        const status = await apiJson<StartupStatus>('/api/station/ready');
        if (stopped) return;
        setStartup(status);
        // Keep asking while something is still wrong: the server clears a "camera did not open"
        // warning when the operator picks a working camera, and the banner must go away with it.
        if (!status.ready || status.warning) timer = window.setTimeout(() => void poll(), 700);
      } catch {
        if (!stopped) timer = window.setTimeout(() => void poll(), 1500);
      }
    };
    void poll();
    return () => {
      stopped = true;
      if (timer) window.clearTimeout(timer);
    };
  }, []);

  useEffect(() => {
    if (activeTab === 'setup' && setupLeftPanel === 'reports') {
      void loadRecentReports();
      void loadReportDir();
      void loadResultDir();
    }
  }, [activeTab, setupLeftPanel, loadRecentReports, loadReportDir, loadResultDir]);

  useEffect(() => {
    return () => {
      Object.values(offUrlsRef.current).forEach((u) => u && URL.revokeObjectURL(u));
    };
  }, []);

  // ---------------------------------------------------------------- bypass / job number
  const focusJobInput = useCallback(() => {
    window.setTimeout(() => jobInputRef.current?.focus(), 0);
  }, []);

  /** After a result: with a part kept for re-check, take focus OUT of the job box so the R shortcut
   * re-checks instead of typing "r" (which would start a new part); otherwise focus it for the next part. */
  const focusAfterResult = useCallback(
    (recheckPending: boolean) => {
      if (recheckPending) {
        window.setTimeout(() => {
          if (document.activeElement === jobInputRef.current) jobInputRef.current?.blur();
        }, 0);
      } else {
        focusJobInput();
      }
    },
    [focusJobInput]
  );


  const cancelJobSync = useCallback(() => {
    if (jobTimerRef.current !== null) {
      window.clearTimeout(jobTimerRef.current);
      jobTimerRef.current = null;
    }
  }, []);

  /** Server state from GET /api/station/mode (page load + ~1 s poll). */
  const applyStationMode = useCallback((mode: StationMode) => {
    setBypass(!!mode.bypass_code_reader);
    setRecheck(mode.recheck ?? null);
    const serverJob = mode.job_number ?? null;
    if (serverJob === serverJobRef.current) return;
    serverJobRef.current = serverJob;
    // Don't overwrite what the operator is typing right now.
    if (jobTimerRef.current !== null || Date.now() - lastJobEditRef.current < 1500) return;
    setJobNumber(serverJob ?? '');
  }, []);

  /** Thread result arrived (manual CHECK or Hercules): the server cleared the job number it used. */
  const clearJobAfterResult = useCallback(
    (recheckPending: boolean) => {
      cancelJobSync();
      serverJobRef.current = null;
      setJobNumber('');
      setJobError('');
      focusAfterResult(recheckPending);
    },
    [cancelJobSync, focusAfterResult]
  );

  const handleJobChange = (value: string) => {
    setJobNumber(value);
    lastJobEditRef.current = Date.now();
    cancelJobSync();
    jobTimerRef.current = window.setTimeout(async () => {
      jobTimerRef.current = null;
      try {
        const mode = await postJson<StationMode>('/api/station/job', { job_number: value.trim() });
        serverJobRef.current = mode.job_number ?? null;
        setJobError('');
      } catch (e) {
        setJobError((e as Error).message);
      }
    }, 300);
  };

  const recheckPendingRef = useRef(false);
  recheckPendingRef.current = recheck !== null;
  useEffect(() => {
    if (bypass && activeTab === 'inspection' && !recheckPendingRef.current) focusJobInput();
  }, [bypass, activeTab, focusJobInput]);

  useEffect(() => cancelJobSync, [cancelJobSync]);

  const openBypassDialog = (enabled: boolean) => {
    setBypassTarget(enabled);
    setBypassPassword('');
    setBypassError('');
    setShowBypassDialog(true);
  };

  const submitBypass = async () => {
    if (!bypassPassword || bypassBusy) return;
    setBypassBusy(true);
    try {
      const mode = await postJson<StationMode>('/api/station/bypass', {
        enabled: bypassTarget,
        password: bypassPassword,
      });
      cancelJobSync();
      setBypass(!!mode.bypass_code_reader);
      serverJobRef.current = mode.job_number ?? null;
      setJobNumber(mode.job_number ?? '');
      setJobError('');
      setInspectError('');
      setShowBypassDialog(false);
      setBypassPassword('');
      setStreamEpoch((e) => ({ ...e, code: e.code + 1 }));
    } catch (e) {
      const msg = (e as Error).message;
      setBypassError(/403/.test(msg) || /invalid/i.test(msg) ? 'Invalid password' : msg);
    } finally {
      setBypassBusy(false);
    }
  };

  // ---------------------------------------------------------------- Hercules + station mode polling (~1 s)
  useEffect(() => {
    let cancelled = false;
    const pollMode = async () => {
      try {
        const res = await fetch(apiUrl('/api/station/mode'));
        if (!res.ok) return;
        const mode: StationMode = await res.json();
        if (!cancelled) applyStationMode(mode);
      } catch {
        /* backend unreachable; keep last state */
      }
    };
    const poll = async () => {
      void pollMode();
      try {
        const res = await fetch(apiUrl('/api/hercules/status'));
        if (!res.ok) throw new Error(String(res.status));
        const status: HerculesStatus = await res.json();
        if (cancelled) return;
        setHerculesStatus(status);
        const ev = status.last_event;
        const seq = ev?.seq ?? 0;
        if (lastHerculesSeqRef.current === null) {
          // Ignore events that happened before this page loaded.
          lastHerculesSeqRef.current = seq;
          return;
        }
        if (seq === lastHerculesSeqRef.current) return;
        lastHerculesSeqRef.current = seq;
        if (!ev?.result) return;
        if (ev.kind === 'scan') {
          setLiveView(viewFromResult(ev.result, true));
          setShowLiveResult(true);
          setInspectError('');
        } else if (ev.kind === 'thread') {
          const result = ev.result;
          setLiveView((prev) => mergeRecheckView(prev, viewFromResult(result)));
          setShowLiveResult(true);
          setInspectError('');
          setRecheck(recheckFromResult(result));
          // The server keeps a job number typed after the scan; the next mode poll restores it.
          clearJobAfterResult(!!result.recheck_pending);
        }
      } catch {
        if (!cancelled) setHerculesStatus(null);
      }
    };
    void poll();
    const id = window.setInterval(() => void poll(), 1000);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [applyStationMode, clearJobAfterResult]);

  // ---------------------------------------------------------------- cameras
  const handleCameraSelect = async (role: CameraRole, value: number) => {
    setCameraBusy(role);
    setNotice('');
    try {
      if (value < 0) {
        const data = await postJson<{ success: boolean; active: ActiveCameras }>('/api/camera/release', { role });
        if (data.active) setActiveCams(data.active);
      } else {
        const data = await postJson<{ success: boolean; message: string; active: ActiveCameras }>(
          '/api/camera/select',
          { role, index: value }
        );
        if (data.active) setActiveCams(data.active);
        if (!data.success) setNotice(data.message || `Failed to open camera for ${ROLE_META[role].short}`);
      }
      setStreamEpoch((e) => ({ ...e, [role]: e[role] + 1 }));
    } catch (e) {
      setNotice((e as Error).message);
      void loadDevices();
    } finally {
      setCameraBusy(null);
    }
  };

  const saveFrame = async (role: CameraRole) => {
    if (frameSaveBusy) return;
    setFrameSaveBusy(role);
    try {
      const data = await apiJson<{ success: boolean; path: string; filename: string; message?: string }>(
        `/api/camera/${role}/save-frame`,
        { method: 'POST' }
      );
      if (data.success) setSavedFrame({ role, path: data.path || data.filename });
      else setNotice(data.message || 'Failed to save frame');
    } catch (e) {
      setNotice((e as Error).message);
    } finally {
      setFrameSaveBusy(null);
    }
  };

  // ---------------------------------------------------------------- LIVE inspection
  const rememberOperator = () => {
    try {
      localStorage.setItem('operatorName', operator);
    } catch {
      /* ignore */
    }
  };

  const job = jobNumber.trim();
  const canCheck = !isInspecting && !recheckBusy && (!bypass || (!!job && activeCams.thread !== null));

  const runInspect = async () => {
    if (!canCheck) return;
    setInspectError('');
    setIsInspecting(true);
    setShowLiveResult(false);
    rememberOperator();
    // The CHECK body carries the job number; a late debounced POST must not re-set it after the server clears it.
    cancelJobSync();
    try {
      const data = await postJson<InspectionResult>(
        '/api/inspect',
        bypass ? { operator, job_number: job } : { operator }
      );
      setLiveView(viewFromResult(data));
      setShowLiveResult(true);
      setRecheck(recheckFromResult(data));
      if (bypass || data.job_number_cleared) clearJobAfterResult(!!data.recheck_pending);
    } catch (e) {
      setInspectError((e as Error).message);
      setLiveView(null);
    } finally {
      setIsInspecting(false);
    }
  };

  /** Re-check the thread only, keeping the stored part number (POST /api/inspect/recheck). */
  const runRecheck = async () => {
    if (!recheck || recheckBusy || isInspecting) return;
    setInspectError('');
    setRecheckBusy(true);
    setShowLiveResult(false);
    rememberOperator();
    try {
      const data = await postJson<InspectionResult>('/api/inspect/recheck', { operator });
      setLiveView((prev) => mergeRecheckView(prev, viewFromResult(data)));
      setShowLiveResult(true);
      setRecheck(recheckFromResult(data));
      if (bypass) focusAfterResult(!!data.recheck_pending);
    } catch (e) {
      setInspectError((e as Error).message);
      setShowLiveResult(true);
    } finally {
      setRecheckBusy(false);
    }
  };

  /** Abandon the pending re-check and start a new part (POST /api/station/recheck/clear). */
  const clearRecheck = async () => {
    if (recheckClearBusy) return;
    setRecheckClearBusy(true);
    try {
      const mode = await apiJson<StationMode>('/api/station/recheck/clear', { method: 'POST' });
      setRecheck(mode.recheck ?? null);
      setInspectError('');
      if (bypass) focusJobInput();
    } catch (e) {
      setInspectError((e as Error).message);
    } finally {
      setRecheckClearBusy(false);
    }
  };

  // ---------------------------------------------------------------- SETUP offline test
  const offlineReady = !!offFiles.code && !!offFiles.thread;
  const offlineLoaded = !!offFiles.code || !!offFiles.thread;

  const handleFile = (role: CameraRole, file: File | null) => {
    const previous = offUrlsRef.current[role];
    if (previous) URL.revokeObjectURL(previous);
    setOffFiles((f) => ({ ...f, [role]: file }));
    setOffUrls((u) => ({ ...u, [role]: file ? URL.createObjectURL(file) : null }));
    setShowOffResult(false);
    setOffView(null);
    setOffError('');
  };

  const clearOfflineImages = () => {
    ROLES.forEach((role) => {
      const u = offUrlsRef.current[role];
      if (u) URL.revokeObjectURL(u);
    });
    setOffFiles({ code: null, thread: null });
    setOffUrls({ code: null, thread: null });
    setOffView(null);
    setShowOffResult(false);
    setOffError('');
  };

  const runOfflineCheck = async () => {
    if (!offlineReady || offBusy) return;
    setOffBusy(true);
    setOffError('');
    setShowOffResult(false);
    rememberOperator();
    try {
      const fd = new FormData();
      fd.append('code_image', offFiles.code as File);
      fd.append('thread_image', offFiles.thread as File);
      fd.append('operator', operator);
      const data = await apiJson<InspectionResult>('/api/inspect/offline', { method: 'POST', body: fd });
      setOffView(viewFromResult(data));
      setShowOffResult(true);
    } catch (e) {
      setOffError((e as Error).message);
      setOffView(null);
    } finally {
      setOffBusy(false);
    }
  };

  const dialogOpen =
    showAuthDialog ||
    showBypassDialog ||
    showChangePassword ||
    showRoiSavedDialog ||
    showParamsSavedDialog ||
    showPasswordChanged ||
    showReportDirSaved ||
    showResultDirSaved ||
    savedFrame !== null;

  const runInspectRef = useRef(runInspect);
  runInspectRef.current = runInspect;
  /** Enter/Space on the re-check card buttons still mean CHECK (new part), never a re-check. */
  const keysMeanCheck = (e: React.KeyboardEvent<HTMLButtonElement>) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      e.stopPropagation();
      if (!e.repeat) void runInspectRef.current();
    }
  };
  const runRecheckRef = useRef(runRecheck);
  runRecheckRef.current = runRecheck;

  // Enter / Space triggers CHECK when focus is not in a form control.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (activeTab !== 'inspection' || dialogOpen) return;
      // R = Re-check thread (only when a re-check is pending and focus is not in a text field).
      if ((e.key === 'r' || e.key === 'R') && !e.ctrlKey && !e.metaKey && !e.altKey) {
        const el = e.target;
        const typing =
          el instanceof HTMLElement &&
          (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT' || el.isContentEditable);
        if (typing || e.repeat) return;
        e.preventDefault();
        void runRecheckRef.current();
        return;
      }
      if (e.key !== 'Enter' && e.key !== ' ') return;
      if (isTypingTarget(e.target) || e.repeat) return;
      e.preventDefault();
      void runInspectRef.current();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [activeTab, dialogOpen]);

  // ---------------------------------------------------------------- tabs / auth
  const handleTabChange = (tab: Tab) => {
    if (tab === 'setup') {
      if (activeTab === 'setup') return;
      setAuthError('');
      setAuthPassword('');
      setShowAuthDialog(true);
      return;
    }
    setRoiDrawMode(null);
    setActiveTab('inspection');
  };

  const handleLogin = async () => {
    if (!authPassword.trim() || authBusy) return;
    setAuthBusy(true);
    try {
      const data = await postJson<{ success: boolean; message: string }>('/api/auth/login', {
        password: authPassword,
      });
      if (data.success) {
        setShowAuthDialog(false);
        setAuthPassword('');
        setRoiDraft(savedRois);
        setParamsNote('');
        void loadParams();
        void loadHerculesConfig();
        setActiveTab('setup');
      } else {
        setAuthError(data.message || 'Invalid password');
      }
    } catch (e) {
      setAuthError((e as Error).message);
    } finally {
      setAuthBusy(false);
    }
  };

  const handleChangePassword = async () => {
    if (newPassword.length < 6) {
      setChangePasswordError('New password must be at least 6 characters');
      return;
    }
    if (newPassword !== confirmPassword) {
      setChangePasswordError('Passwords do not match');
      return;
    }
    try {
      const data = await postJson<{ success: boolean; message: string }>('/api/auth/change-password', {
        old_password: oldPassword,
        new_password: newPassword,
      });
      if (data.success) {
        setShowChangePassword(false);
        setOldPassword('');
        setNewPassword('');
        setConfirmPassword('');
        setChangePasswordError('');
        setShowPasswordChanged(true);
      } else {
        setChangePasswordError(data.message || 'Failed to change password');
      }
    } catch (e) {
      setChangePasswordError((e as Error).message);
    }
  };

  // ---------------------------------------------------------------- ROI editing
  const updateRoiField = (role: CameraRole, field: keyof ROI, raw: string) => {
    const value = Math.max(0, parseInt(raw, 10) || 0);
    setRoiDraft((r) => {
      const base = r[role] ?? { x: 0, y: 0, width: 0, height: 0 };
      return { ...r, [role]: { ...base, [field]: value } };
    });
  };

  const saveRois = async () => {
    for (const role of ROLES) {
      const roi = roiDraft[role];
      if (roi && (roi.width <= 0 || roi.height <= 0)) {
        setRoiSaveState('error');
        setRoiSaveError(`${ROLE_META[role].roiLabel}: width and height must be > 0 (Clear it to use the full frame).`);
        window.setTimeout(() => setRoiSaveState('idle'), 3000);
        return;
      }
    }
    setRoiSaveState('saving');
    setRoiSaveError('');
    try {
      const data = await postJson<RoiConfig>('/api/config/rois', roiDraft);
      const rois = { code: data.code ?? null, thread: data.thread ?? null };
      setSavedRois(rois);
      setRoiDraft(rois);
      setRoiSaveState('saved');
      setShowRoiSavedDialog(true);
      window.setTimeout(() => setRoiSaveState('idle'), 2500);
    } catch (e) {
      setRoiSaveState('error');
      setRoiSaveError((e as Error).message);
      window.setTimeout(() => setRoiSaveState('idle'), 3000);
    }
  };

  // ---------------------------------------------------------------- detection params
  const saveDetectionParams = async () => {
    setParamsSaveState('saving');
    setParamsSaveError('');
    try {
      setParams(await postJson<DetectionParams>('/api/config/detection', params));
      setParamsNote('');
      setParamsSaveState('saved');
      setShowParamsSavedDialog(true);
      window.setTimeout(() => setParamsSaveState('idle'), 2500);
    } catch (e) {
      setParamsSaveState('error');
      setParamsSaveError((e as Error).message);
      window.setTimeout(() => setParamsSaveState('idle'), 3000);
    }
  };

  const resetParamsToDefaults = async () => {
    try {
      setParams(await apiJson<DetectionParams>('/api/config/detection-defaults'));
      setParamsNote('Defaults loaded — click Save to apply.');
    } catch (e) {
      setParamsNote(`Could not load defaults: ${(e as Error).message}`);
    }
  };

  // ---------------------------------------------------------------- Hercules config
  const saveHerculesConfig = async () => {
    setHerculesSaveState('saving');
    setHerculesSaveError('');
    try {
      const data = await postJson<HerculesConfig>('/api/config/hercules', herculesConfig);
      setHerculesConfig({ ...DEFAULT_HERCULES, ...data });
      setHerculesSaveState('saved');
      window.setTimeout(() => setHerculesSaveState('idle'), 2500);
    } catch (e) {
      setHerculesSaveState('error');
      setHerculesSaveError((e as Error).message);
      window.setTimeout(() => setHerculesSaveState('idle'), 3000);
    }
  };

  // ---------------------------------------------------------------- reports
  const browseReportDir = async () => {
    setBrowseBusy(true);
    setReportDirError('');
    try {
      const data = await postJson<{ directory: string | null }>('/api/report/browse-directory', {});
      if (data.directory) setReportDir(data.directory);
    } catch (e) {
      setReportDirError((e as Error).message);
    } finally {
      setBrowseBusy(false);
    }
  };

  const saveReportDir = async (directory: string | null) => {
    setReportDirSaveState('saving');
    setReportDirError('');
    try {
      const data = await postJson<{ success: boolean; directory: string | null; message?: string }>(
        '/api/report/set-directory',
        { directory }
      );
      if (!data.success) throw new Error(data.message || 'Failed to save report folder');
      setReportDir(data.directory ?? '');
      setReportDirSaveState('saved');
      setShowReportDirSaved(true);
      window.setTimeout(() => setReportDirSaveState('idle'), 2500);
      void loadRecentReports();
    } catch (e) {
      setReportDirSaveState('error');
      setReportDirError((e as Error).message);
      window.setTimeout(() => setReportDirSaveState('idle'), 3000);
    }
  };

  const browseResultDir = async () => {
    setResultBrowseBusy(true);
    setResultDirError('');
    try {
      const data = await postJson<{ directory: string | null }>('/api/result-images/browse-directory', {});
      if (data.directory) setResultDir(data.directory);
    } catch (e) {
      setResultDirError((e as Error).message);
    } finally {
      setResultBrowseBusy(false);
    }
  };

  const saveResultDir = async (directory: string | null) => {
    setResultDirSaveState('saving');
    setResultDirError('');
    try {
      const data = await postJson<{ success: boolean; directory: string | null; message?: string }>(
        '/api/result-images/set-directory',
        { directory }
      );
      if (!data.success) throw new Error(data.message || 'Failed to save result images folder');
      setResultDir(data.directory ?? '');
      setResultDirSaveState('saved');
      setShowResultDirSaved(true);
      window.setTimeout(() => setResultDirSaveState('idle'), 2500);
    } catch (e) {
      setResultDirSaveState('error');
      setResultDirError((e as Error).message);
      window.setTimeout(() => setResultDirSaveState('idle'), 3000);
    }
  };

  const lookupReports = async () => {
    const part = reportPart.trim();
    if (!part) return;
    setReportLookupState('loading');
    setReportLookupError('');
    try {
      const data = await apiJson<ReportRecord[]>(`/api/reports/by-part/${encodeURIComponent(part)}`);
      setReportLookupResults(data);
      setReportLookupState('done');
    } catch (e) {
      setReportLookupResults([]);
      setReportLookupState('error');
      setReportLookupError((e as Error).message);
    }
  };

  // ---------------------------------------------------------------- feed helpers
  const inSetup = activeTab === 'setup';
  // Which result (if any) the centre feeds should reflect.
  // Offline results show only on the Offline test tab; ROIs are drawn on the original uploads / live feeds.
  const feedView: ResultView | null = inSetup
    ? showOffResult && setupLeftPanel === 'offline'
      ? offView
      : null
    : showLiveResult
      ? liveView
      : null;

  const streamSrc = (role: CameraRole) =>
    activeCams[role] !== null ? apiUrl(`/api/camera/${role}/stream?e=${streamEpoch[role]}`) : null;

  /** Uploaded offline images replace the live feed in SETUP while loaded. */
  const usesUpload = (role: CameraRole) => inSetup && !!offUrls[role];

  const annotatedFor = (role: CameraRole) => (role === 'code' ? feedView?.code_image : feedView?.thread_image) ?? null;

  /** INSPECTION with the 2D reader bypassed: the code feed is replaced by a placeholder (stream not requested). */
  const isBypassedFeed = (role: CameraRole) => bypass && !inSetup && role === 'code';

  const feedSrc = (role: CameraRole): string | null => {
    if (isBypassedFeed(role)) return null;
    const annotated = annotatedFor(role);
    if (annotated) return annotated;
    if (usesUpload(role)) return offUrls[role];
    return streamSrc(role);
  };

  const roiDisplayFor = (role: CameraRole) => {
    const roi = inSetup ? roiDraft[role] : savedRois[role];
    const part = role === 'code' ? feedView?.code : feedView?.thread;
    return getRoiDisplay(roi, ROLE_META[role].roiLabel, part ? part.passed : null);
  };

  const overlayMode: FeedOverlayMode = feedView?.overall ? (feedView.overall === 'GO' ? 'go' : 'nogo') : 'none';
  const liveCount = ROLES.filter((r) => activeCams[r] !== null).length;

  const cameraFeedControl = (role: CameraRole) => {
    const active = activeCams[role];
    return (
      <div className="flex items-center gap-1.5 rounded-full border border-white/25 bg-black/55 py-1 pl-1 pr-1.5 text-white shadow-md">
        <select
          aria-label={`${ROLE_META[role].short} cam`}
          value={active ?? -1}
          onChange={(e) => void handleCameraSelect(role, Number(e.target.value))}
          onFocus={() => void loadDevices()}
          disabled={cameraBusy !== null}
          title={`Select server camera for ${ROLE_META[role].short}`}
          className="h-7 w-[10.5rem] max-w-full truncate rounded-full border border-white/20 bg-black/40 px-2.5 text-xs font-semibold text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-teal-400 disabled:cursor-not-allowed disabled:opacity-60 [&>option]:bg-slate-900 [&>option]:text-white"
        >
          <option value={-1}>{devices.length === 0 ? 'No camera detected' : '— Off —'}</option>
          {devices.map((d) => (
            <option key={d.index} value={d.index}>
              {d.label}
            </option>
          ))}
        </select>
        {active !== null ? (
          <Badge variant="destructive" className="w-[4rem] shrink-0 justify-center bg-red-600 text-white">
            <span className="mr-1.5 inline-block h-2 w-2 animate-ping rounded-full bg-white" />
            LIVE
          </Badge>
        ) : (
          <Badge variant="secondary" className="w-[4rem] shrink-0 justify-center bg-white/15 text-slate-200">
            OFF
          </Badge>
        )}
      </div>
    );
  };

  const renderFeeds = () => (
    <main className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-y-auto bg-black lg:flex-row lg:overflow-hidden">
      {ROLES.map((role, i) => {
        const src = feedSrc(role);
        const bypassed = isBypassedFeed(role);
        const resultShown = !bypassed && !!annotatedFor(role);
        const upload = usesUpload(role);
        const live = !resultShown && !upload;
        return (
          <div
            key={role}
            className={`flex min-h-[16rem] min-w-0 flex-1 flex-col lg:min-h-0 ${
              i === 0 ? 'border-b border-slate-800 lg:border-b-0 lg:border-r' : ''
            }`}
          >
            <FeedStage
              chip={upload ? `${ROLE_META[role].chip} · UPLOADED` : ROLE_META[role].chip}
              testId={`feed-${role}`}
              src={src}
              live={live && !!src}
              placeholder={
                bypassed ? (
                  <div
                    data-testid="bypass-placeholder"
                    className="max-w-sm rounded-xl border-2 border-amber-400/60 bg-slate-900/90 px-6 py-5 text-center shadow-lg"
                  >
                    <Keyboard className="mx-auto h-10 w-10 text-amber-300" />
                    <p className="mt-3 text-lg font-bold uppercase tracking-wide text-amber-200">2D reader bypassed</p>
                    <p className="mt-1 text-sm text-slate-300">Job number entered manually</p>
                    {job && <p className="mt-3 break-all font-mono text-base font-semibold text-white">{job}</p>}
                  </div>
                ) : (
                  'Camera not connected'
                )
              }
              roiDisplay={bypassed ? null : roiDisplayFor(role)}
              drawEnabled={inSetup && roiDrawMode === role}
              onRoiDrawn={(roi) => setRoiDraft((r) => ({ ...r, [role]: roi }))}
              cameraControl={upload || bypassed ? undefined : cameraFeedControl(role)}
              toolbar={
                <FeedToolbar
                  showSave={!bypassed && live && activeCams[role] !== null}
                  frameSaveBusy={frameSaveBusy === role}
                  onSaveFrame={() => void saveFrame(role)}
                  backLabel={resultShown ? (inSetup ? 'Show original' : 'Back to live') : undefined}
                  onBack={
                    resultShown ? () => (inSetup ? setShowOffResult(false) : setShowLiveResult(false)) : undefined
                  }
                />
              }
              overlay={
                role === 'thread' && feedView ? (
                  <FeedOverlay mode={overlayMode} detail={overlayDetail(feedView)} reportUrl={feedView.report_url} />
                ) : undefined
              }
            />
          </div>
        );
      })}
    </main>
  );

  // ---------------------------------------------------------------- shared fragments
  const resultsBlock = (
    view: ResultView | null,
    busy: boolean,
    error: string,
    testId: string,
    emptyText: string,
    jobMode = false,
    /** Busy state for the 2D Code / Job number row (a thread re-check keeps it as is). */
    codeBusy: boolean = busy
  ) => (
    <div className="space-y-3" data-testid={testId}>
      <p className="text-xs font-bold uppercase tracking-wide text-slate-500">Results</p>
      <div className="flex items-center justify-between rounded-lg border bg-slate-50 p-3">
        <span className="font-semibold">{jobMode ? 'Job number' : '2D Code'}</span>
        <StatusIcon
          status={
            jobMode
              ? codeBusy
                ? 'processing'
                : job || view?.code?.passed
                  ? 'pass'
                  : 'idle'
              : statusFor(codeBusy, view?.code)
          }
        />
      </div>
      <div className="flex items-center justify-between rounded-lg border bg-slate-50 p-3">
        <span className="font-semibold">Thread</span>
        <StatusIcon status={statusFor(busy, view?.thread)} />
      </div>

      {view && !busy && view.overall && (view.recheck || view.attempt > 1) && (
        <div className="flex items-center gap-2" data-testid={`${testId}-attempt`}>
          <Badge className="border-transparent bg-amber-100 text-amber-800">Re-check #{Math.max(1, view.attempt - 1)}</Badge>
          <span className="text-sm font-semibold text-slate-700">Attempt {view.attempt}</span>
        </div>
      )}

      {view && !busy ? (
        <div className="space-y-1">
          {view.code && isManualJob(view) && (
            <p className="break-all text-sm text-muted-foreground">
              <span className="font-semibold text-slate-700">Job number:</span>{' '}
              {view.decoded_number ?? view.code.text ?? '—'} {view.recheck ? '(kept)' : '(manual)'}
            </p>
          )}
          {view.code && !isManualJob(view) && (
            <p className="break-all text-sm text-muted-foreground">
              <span className="font-semibold text-slate-700">2D Code:</span>{' '}
              {view.code.passed && view.recheck
                ? `${view.decoded_number ?? view.code.text ?? ''} (kept from earlier read)`
                : view.code.passed
                ? `${view.code.text ?? view.decoded_number ?? ''}${view.code.format ? ` (${view.code.format})` : ''}`
                : `NOT READ${view.code.message ? ` — ${view.code.message}` : ''}`}
            </p>
          )}
          {view.thread ? (
            <p className="text-sm text-muted-foreground">
              <span className="font-semibold text-slate-700">Thread:</span> {threadStateLabel(view.thread.state)}
              {view.thread.message ? ` — ${view.thread.message}` : ''}
            </p>
          ) : (
            <p className="text-sm text-muted-foreground">
              <span className="font-semibold text-slate-700">Thread:</span> waiting for thread check…
            </p>
          )}
          {typeof view.elapsed_ms === 'number' && (
            <p className="flex items-center gap-1.5 text-sm text-muted-foreground" data-testid="inspection-time">
              <Timer className="h-4 w-4 text-teal-600" />
              <span className="font-semibold text-slate-700">Inspection time:</span> {formatElapsed(view.elapsed_ms)}
            </p>
          )}
          {(() => {
            const note = resultImagesNote(view, resultDirLive?.stamp === pendingStamp ? resultDirLive : null);
            if (!note) return null;
            const tone = note.tone === 'bad' ? 'font-semibold text-red-600'
              : note.tone === 'warn' ? 'font-semibold text-amber-700' : 'text-muted-foreground';
            return (
              <p data-testid="result-images-status" className={`text-xs ${tone}`}>
                {note.text}
                {' · '}
                <a href={apiUrl('/api/result-images/view')} target="_blank" rel="noreferrer" className="underline">
                  live view
                </a>
              </p>
            );
          })()}
        </div>
      ) : (
        !error && !busy && <p className="text-sm text-muted-foreground">{emptyText}</p>
      )}

      {!busy && view?.thread?.state === 'NOT_VISIBLE' && (
        <div className="flex gap-2 rounded-lg border border-amber-200 bg-amber-50 p-3 text-sm font-medium text-amber-800">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
          <span>{NOT_VISIBLE_HINT}</span>
        </div>
      )}

      {!busy && view?.report_url && (
        <ReportPdfLink
          reportUrl={view.report_url}
          reportId={view.report_id}
          className={`rounded-lg border p-3 ${
            view.overall === 'GO' ? 'border-teal-200 bg-teal-50' : 'border-red-200 bg-red-50'
          }`}
        />
      )}

      {error && (
        <div role="alert" className="flex gap-2 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700">
          <XCircle className="mt-0.5 h-4 w-4 shrink-0" />
          <span>{error}</span>
        </div>
      )}
    </div>
  );

  const reportCard = (record: ReportRecord) => {
    const isGo = record.overall_result === 'GO';
    return (
      <div key={record.report_id} className="space-y-2 rounded-lg border border-slate-200 bg-slate-50 p-3">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <p className="break-all font-semibold text-slate-800">{record.decoded_number ?? 'UNREAD'}</p>
            <p className="text-xs text-muted-foreground">{formatTimestamp(record.timestamp)}</p>
          </div>
          <Badge variant={isGo ? 'default' : 'destructive'} className="shrink-0">
            {isGo ? 'GO' : 'NO_GO'}
          </Badge>
        </div>
        {record.report_url ? (
          <a
            href={apiUrl(record.report_url)}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1 text-sm font-semibold text-teal-600 underline hover:text-teal-800"
          >
            <FileText className="h-4 w-4" />
            Open PDF report
          </a>
        ) : (
          <p className="text-xs text-amber-700">PDF file not available for this record.</p>
        )}
      </div>
    );
  };

  const herculesLine = (() => {
    const s = herculesStatus;
    if (!s || !s.enabled) return { text: 'Hercules: off', tone: 'text-slate-500' };
    if (bypass && !job) return { text: 'Hercules: waiting for job number', tone: 'text-amber-700' };
    if (s.client_connected)
      return { text: `Hercules: connected${s.client_addr ? ` (${s.client_addr})` : ''}`, tone: 'text-emerald-700' };
    if (s.listening) return { text: `Hercules: listening on :${s.port}`, tone: 'text-teal-700' };
    return { text: 'Hercules: not listening', tone: 'text-amber-700' };
  })();

  return (
    <div className="flex h-screen flex-col overflow-hidden bg-slate-100">
      <header className="z-40 shrink-0 border-b border-slate-200 bg-white shadow-sm">
        <div className="grid min-h-[5rem] grid-cols-[1fr_auto_1fr] items-center gap-3 px-6 py-3">
          <div className="flex min-w-0 flex-wrap items-center justify-start gap-2">
            {bypass && (
              <Badge
                data-testid="bypass-badge"
                className="shrink-0 border-transparent bg-amber-100 px-3 py-1.5 text-sm text-amber-800"
              >
                <Keyboard className="mr-1.5 h-4 w-4" />
                2D READER BYPASSED
              </Badge>
            )}
            {liveCount === 2 ? (
              <Badge variant="destructive" data-testid="live-badge" className="shrink-0 px-3 py-1.5 text-sm">
                <span className="mr-2 inline-block h-2 w-2 animate-ping rounded-full bg-red-600" />
                2/2 CAMERAS LIVE
              </Badge>
            ) : (
              <Badge variant="secondary" data-testid="live-badge" className="shrink-0 px-3 py-1.5 text-sm">
                {liveCount}/2 CAMERAS LIVE
              </Badge>
            )}
          </div>
          <h1 className="max-w-[min(92vw,48rem)] bg-gradient-to-r from-teal-600 to-teal-800 bg-clip-text px-2 text-center text-xl font-extrabold leading-tight tracking-tight text-transparent [text-wrap:balance] md:text-2xl lg:text-3xl xl:text-4xl">
            CAMSHAFT 2D MATRIX &amp; THREAD INSPECTION
          </h1>
          <div className="flex items-center justify-end">
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              src="/logo.jpeg"
              alt="Perfect Gauging Solutions"
              className="h-11 w-auto max-w-full shrink-0 object-contain md:h-12 lg:h-14"
            />
          </div>
        </div>
      </header>

      {startup && startup.error && (
        <div
          data-testid="startup-banner"
          className="flex shrink-0 items-center gap-2 border-b border-red-300 bg-red-100 px-6 py-2 text-sm font-semibold text-red-900"
        >
          <AlertTriangle className="h-4 w-4" />
          <span>Station startup failed: {startup.error}</span>
        </div>
      )}

      {startup && !startup.error && (startup.warning || !startup.ready) && (
        <div
          data-testid="startup-banner"
          className="flex shrink-0 items-center gap-2 border-b border-amber-300 bg-amber-100 px-6 py-2 text-sm font-semibold text-amber-900"
        >
          {startup.warning ? <AlertTriangle className="h-4 w-4" /> : <Loader2 className="h-4 w-4 animate-spin" />}
          <span>
            {startup.warning
              ? startup.warning
              : `Starting the station: ${startup.stage}${startup.detail ? ` — ${startup.detail}` : ''} (${startup.elapsed_s.toFixed(0)}s)`}
          </span>
        </div>
      )}

      <div className="shrink-0 border-b border-slate-200 bg-white">
        <div className="flex items-center justify-between gap-4 px-6">
          <div className="flex gap-2">
            <button
              type="button"
              onClick={() => handleTabChange('inspection')}
              className={`relative px-6 py-3 text-sm font-semibold transition-all ${
                activeTab === 'inspection'
                  ? 'border-b-2 border-teal-600 text-teal-600'
                  : 'text-slate-600 hover:text-slate-900'
              }`}
            >
              <Play className="mr-2 inline-block h-4 w-4" />
              INSPECTION
            </button>
            <button
              type="button"
              onClick={() => handleTabChange('setup')}
              className={`relative px-6 py-3 text-sm font-semibold transition-all ${
                activeTab === 'setup' ? 'border-b-2 border-teal-600 text-teal-600' : 'text-slate-600 hover:text-slate-900'
              }`}
            >
              <Settings className="mr-2 inline-block h-4 w-4" />
              SETUP
            </button>
          </div>
          {activeTab === 'setup' && (
            <Button
              variant="outline"
              size="sm"
              className="shrink-0 border-teal-300"
              onClick={() => {
                setChangePasswordError('');
                setOldPassword('');
                setNewPassword('');
                setConfirmPassword('');
                setShowChangePassword(true);
              }}
            >
              <Lock className="mr-2 h-4 w-4" />
              Change password
            </Button>
          )}
        </div>
      </div>

      {notice && (
        <div
          role="alert"
          className="flex shrink-0 items-center gap-2 border-b border-red-200 bg-red-50 px-6 py-2 text-sm text-red-700"
        >
          <XCircle className="h-4 w-4 shrink-0" />
          <span className="min-w-0 flex-1">{notice}</span>
          <button
            type="button"
            aria-label="Dismiss"
            className="rounded p-1 hover:bg-red-100"
            onClick={() => setNotice('')}
          >
            <X className="h-4 w-4" />
          </button>
        </div>
      )}

      <div className="flex min-h-0 flex-1">
        {activeTab === 'inspection' ? (
          <>
            <SidePanel side="left" tabs={[{ id: 'station', label: 'Station' }]} active="station" onTabChange={() => {}}>
              <div className="space-y-4">
                <div
                  data-testid="bypass-card"
                  className={`rounded-lg border p-3 ${
                    bypass ? 'border-amber-300 bg-amber-50' : 'border-slate-200 bg-slate-50'
                  }`}
                >
                  <div className="flex items-center justify-between gap-3">
                    <Label className="flex items-center gap-2 normal-case text-slate-800" htmlFor="bypass-switch">
                      <Lock className="h-4 w-4 text-slate-500" />
                      Bypass 2D reader
                    </Label>
                    <Switch
                      id="bypass-switch"
                      aria-label="Bypass 2D reader"
                      checked={bypass}
                      onCheckedChange={(v) => openBypassDialog(v)}
                    />
                  </div>
                  <p className={`mt-2 text-xs ${bypass ? 'text-amber-800' : 'text-muted-foreground'}`}>
                    {bypass
                      ? 'ON: operator enters the job number; only the thread is checked.'
                      : 'Password required to change.'}
                  </p>
                </div>

                <div className="rounded-lg border border-teal-200 bg-teal-50 p-4" data-testid="last-part">
                  <p className="text-xs font-bold uppercase text-teal-600">Last part</p>
                  <p className="mt-1 break-all font-mono text-xl font-bold text-teal-900">
                    {liveView ? liveView.decoded_number ?? 'UNREAD' : '—'}
                  </p>
                  {liveView ? (
                    <>
                      <p className="mt-1 text-sm text-teal-800">
                        {liveView.code?.format ? `${liveView.code.format} · ` : ''}
                        {liveView.timestamp ? formatTimestamp(liveView.timestamp) : ''}
                      </p>
                      <p className="mt-3 text-sm font-medium text-teal-700">
                        {liveView.overall
                          ? `${liveView.overall === 'GO' ? 'GO' : 'NO-GO'} · Thread ${threadStateLabel(liveView.thread?.state)}`
                          : 'Scanned · waiting for thread check'}
                        {liveView.overall && liveView.attempt > 1 ? ` · Attempt ${liveView.attempt}` : ''}
                      </p>
                    </>
                  ) : (
                    <p className="mt-1 text-sm text-teal-800">No part checked yet.</p>
                  )}
                </div>

                <div className="space-y-2 text-sm">
                  {ROLES.map((role) => {
                    const roi = savedRois[role];
                    return (
                      <div key={role} className="rounded-md border bg-slate-50 p-3" data-testid={`rule-${role}`}>
                        <p className="font-semibold text-slate-700">{ROLE_META[role].short} camera</p>
                        <p>
                          {role === 'code'
                            ? bypass
                              ? 'Job number entered by operator'
                              : '2D code must be READ'
                            : 'Thread must be PRESENT'}
                        </p>
                        <p className="mt-1 text-xs text-muted-foreground">
                          {role === 'code' && bypass
                            ? '2D reader bypassed'
                            : roi
                              ? `ROI: set (${roi.width}×${roi.height} px)`
                              : 'ROI: full frame'}
                        </p>
                      </div>
                    );
                  })}
                </div>
              </div>
            </SidePanel>

            {renderFeeds()}

            <SidePanel side="right" tabs={[{ id: 'actions', label: 'Actions' }]} active="actions" onTabChange={() => {}}>
              <div className="flex min-h-full flex-col gap-4">
                {recheck && (
                  <div
                    data-testid="recheck-card"
                    className="space-y-2 rounded-lg border-2 border-amber-300 bg-amber-50 px-3 py-2.5 shadow-sm"
                  >
                    <p className="flex items-center gap-1.5 text-xs font-bold uppercase tracking-wide text-amber-800">
                      <RotateCcw className="h-3.5 w-3.5 shrink-0" />
                      Thread re-check pending
                    </p>
                    <div className="flex min-w-0 items-center gap-2">
                      <p
                        className="min-w-0 flex-1 truncate font-mono text-base font-bold text-slate-900"
                        title={recheck.part}
                      >
                        {recheck.part}
                      </p>
                      <span
                        data-testid="recheck-chip"
                        className="shrink-0 whitespace-nowrap rounded-full bg-amber-200 px-2 py-0.5 text-[11px] font-bold uppercase text-amber-900"
                        title={`${recheck.attempts > 0 ? `Attempt ${recheck.attempts}` : 'Not checked yet'} · ${recheckStateLabel(recheck.last_state)}`}
                      >
                        {recheck.attempts > 0 ? `Attempt ${recheck.attempts}` : 'Not checked'} ·{' '}
                        {recheckStateShort(recheck.last_state)}
                      </span>
                    </div>
                    <p
                      className="truncate text-xs text-amber-900/80"
                      title="Re-check the thread only, keeping the part number. Hercules: send threadpresence again, or use Re-check thread (R)."
                    >
                      {recheck.source === 'job' ? 'Job number' : '2D code'} kept — Hercules: send threadpresence again,
                      or:
                    </p>
                    <div className="flex gap-2">
                      <Button
                        className="h-10 flex-1 bg-amber-500 px-2 font-bold text-white shadow hover:bg-amber-600"
                        disabled={recheckBusy || isInspecting}
                        onClick={(e) => {
                          e.currentTarget.blur();
                          void runRecheck();
                        }}
                        onKeyDown={keysMeanCheck}
                        title="Re-check thread (shortcut R)"
                      >
                        {recheckBusy ? (
                          <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />
                        ) : (
                          <RotateCcw className="mr-1.5 h-4 w-4" />
                        )}
                        Re-check thread
                        <kbd className="ml-1.5 rounded border border-white/50 px-1 text-[10px] font-semibold">R</kbd>
                      </Button>
                      <Button
                        variant="outline"
                        className="h-10 border-amber-300 bg-white px-3"
                        disabled={recheckClearBusy || recheckBusy}
                        onClick={(e) => {
                          e.currentTarget.blur();
                          void clearRecheck();
                        }}
                        onKeyDown={keysMeanCheck}
                      >
                        New part
                      </Button>
                    </div>
                    <p data-testid="recheck-keys" className="text-[11px] leading-snug text-amber-900/80">
                      <kbd className="rounded border border-amber-400 bg-white px-1 font-semibold">R</kbd> re-check this
                      part · <kbd className="rounded border border-amber-400 bg-white px-1 font-semibold">Enter</kbd>{' '}
                      CHECK a new part
                      {recheck.expires_in_s != null && (
                        <> · kept {Math.max(1, Math.ceil(recheck.expires_in_s / 60))} min</>
                      )}
                    </p>
                  </div>
                )}
                {bypass && (
                  <div className="space-y-1">
                    <Label htmlFor="job-number">
                      Job number <span className="text-red-600">*</span>
                    </Label>
                    <Input
                      id="job-number"
                      ref={jobInputRef}
                      className="h-12 font-mono text-lg"
                      placeholder="Enter job number"
                      autoComplete="off"
                      maxLength={64}
                      required
                      value={jobNumber}
                      onChange={(e) => handleJobChange(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') {
                          e.preventDefault();
                          void runInspect();
                        }
                      }}
                    />
                    {jobError ? (
                      <p className="text-xs font-medium text-red-600" role="alert">
                        {jobError}
                      </p>
                    ) : (
                      <p className="text-xs text-muted-foreground">
                        Letters, digits, - _ . / (max 64). Cleared after every thread check.
                      </p>
                    )}
                  </div>
                )}
                <div className="space-y-1">
                  <Label htmlFor="operator">Operator</Label>
                  <Input
                    id="operator"
                    className="h-12 text-lg"
                    placeholder="Operator name"
                    value={operator}
                    onChange={(e) => setOperator(e.target.value)}
                  />
                </div>

                <div className="border-t border-slate-200 pt-4">
                  {resultsBlock(
                    liveView,
                    isInspecting || recheckBusy,
                    inspectError,
                    'results',
                    'Run CHECK to see results.',
                    bypass,
                    isInspecting
                  )}
                </div>

                <p className={`text-sm ${herculesLine.tone}`} data-testid="hercules-line">
                  {herculesLine.text}
                </p>

                {/* Sticky so the CHECK button stays on screen however tall the results get. */}
                <div className="sticky bottom-0 z-10 -mx-4 -mb-4 mt-auto space-y-2 bg-white px-4 pb-4 pt-2">
                  {bypass && !isInspecting && !canCheck && (
                    <p className="text-center text-xs text-amber-700" data-testid="check-hint">
                      {!job ? 'Enter the job number to enable CHECK.' : 'Thread camera is not live.'}
                    </p>
                  )}
                  <Button
                    variant="success"
                    size="xl"
                    className="w-full shadow-lg"
                    disabled={!canCheck}
                    onClick={() => void runInspect()}
                  >
                    {isInspecting ? (
                      <>
                        <Loader2 className="mr-3 h-7 w-7 animate-spin" />
                        CHECKING…
                      </>
                    ) : (
                      <>
                        <ClipboardCheck className="mr-3 h-7 w-7" />
                        CHECK
                      </>
                    )}
                  </Button>
                  {recheck && (
                    <p className="text-center text-xs font-medium text-amber-700" data-testid="check-new-part-hint">
                      CHECK reads a new {bypass ? 'job number' : '2D code'} (new part)
                    </p>
                  )}
                </div>
              </div>
            </SidePanel>
          </>
        ) : (
          <>
            <SidePanel
              side="left"
              tabs={[
                { id: 'rois', label: 'ROIs' },
                { id: 'offline', label: 'Offline test' },
                { id: 'reports', label: 'Reports' },
              ]}
              active={setupLeftPanel}
              onTabChange={(id) => {
                setSetupLeftPanel(id as 'rois' | 'offline' | 'reports');
                if (id !== 'rois') setRoiDrawMode(null);
              }}
            >
              {setupLeftPanel === 'rois' && (
                <div className="space-y-2">
                  <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Draw ROI on feed</p>
                  <p className="text-xs text-muted-foreground">
                    Optional. Select a region, then drag on the matching camera feed. No ROI = the full frame is
                    inspected.
                    {offlineLoaded ? ' Feeds currently show the Offline test images.' : ''}
                  </p>
                  {ROLES.map((role) => {
                    const roi = roiDraft[role];
                    return (
                      <div key={role} className="space-y-2 rounded-lg border border-slate-200 bg-slate-50 p-3">
                        <Button
                          size="sm"
                          variant={roiDrawMode === role ? 'default' : 'outline'}
                          className="w-full justify-start text-left"
                          onClick={() => setRoiDrawMode((m) => (m === role ? null : role))}
                        >
                          <Crosshair className="mr-2 h-4 w-4" />
                          {ROLE_META[role].roiLabel}
                        </Button>
                        {roiDrawMode === role && (
                          <p className="rounded-md border border-teal-200 bg-teal-50 px-2 py-1.5 text-xs text-teal-800">
                            Drag on the {ROLE_META[role].short.toLowerCase()} feed to draw the box.
                          </p>
                        )}
                        <div className="grid grid-cols-4 gap-1.5">
                          {(
                            [
                              ['x', 'X'],
                              ['y', 'Y'],
                              ['width', 'W'],
                              ['height', 'H'],
                            ] as [keyof ROI, string][]
                          ).map(([field, short]) => (
                            <div key={field} className="space-y-1">
                              <Label className="text-[10px]" htmlFor={`roi-${role}-${field}`}>
                                {short}
                              </Label>
                              <Input
                                id={`roi-${role}-${field}`}
                                type="number"
                                min={0}
                                step={1}
                                className="h-9 px-1.5 text-xs"
                                placeholder="—"
                                value={roi ? roi[field] : ''}
                                onChange={(e) => updateRoiField(role, field, e.target.value)}
                              />
                            </div>
                          ))}
                        </div>
                        <div className="flex items-center justify-between gap-2">
                          <p className="text-xs text-muted-foreground">
                            {roi ? `${roi.width}×${roi.height} px` : 'Full frame (no ROI)'}
                          </p>
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-8 px-2 text-xs"
                            disabled={!roi}
                            onClick={() => setRoiDraft((r) => ({ ...r, [role]: null }))}
                          >
                            <Eraser className="mr-1 h-3.5 w-3.5" />
                            Clear (use full frame)
                          </Button>
                        </div>
                      </div>
                    );
                  })}
                  <SaveButton state={roiSaveState} error={roiSaveError} label="Save ROIs" onClick={() => void saveRois()} />
                </div>
              )}

              {setupLeftPanel === 'offline' && (
                <div className="space-y-4">
                  <div>
                    <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Offline test</p>
                    <p className="mt-1 text-xs text-muted-foreground">
                      Upload one image per camera and run a CHECK without the live cameras. Saved ROIs are applied and a
                      PDF report is written. While images are loaded the centre feeds show them.
                    </p>
                  </div>
                  <div className="space-y-2">
                    {ROLES.map((role) => (
                      <div key={role} className="space-y-1">
                        <input
                          ref={(el) => {
                            fileInputs.current[role] = el;
                          }}
                          type="file"
                          accept="image/*"
                          className="hidden"
                          aria-label={ROLE_META[role].upload}
                          data-testid={`upload-${role}`}
                          onChange={(e) => {
                            handleFile(role, e.target.files?.[0] ?? null);
                            e.target.value = '';
                          }}
                        />
                        <Button
                          variant="outline"
                          className="h-11 w-full justify-start"
                          onClick={() => fileInputs.current[role]?.click()}
                        >
                          {offFiles[role] ? (
                            <CheckCircle2 className="mr-2 h-4 w-4 shrink-0 text-emerald-600" />
                          ) : (
                            <ImageUp className="mr-2 h-4 w-4 shrink-0" />
                          )}
                          Upload {ROLE_META[role].upload}
                        </Button>
                        <p className="truncate text-xs text-muted-foreground" title={offFiles[role]?.name}>
                          {offFiles[role]?.name ?? 'No file chosen'}
                        </p>
                      </div>
                    ))}
                    <Button
                      size="sm"
                      variant="ghost"
                      className="w-full"
                      disabled={!offlineLoaded}
                      onClick={clearOfflineImages}
                    >
                      <Trash2 className="mr-2 h-4 w-4" />
                      Clear images (back to live feeds)
                    </Button>
                  </div>
                  <Button
                    variant="success"
                    size="lg"
                    className="w-full shadow"
                    disabled={!offlineReady || offBusy}
                    onClick={() => void runOfflineCheck()}
                  >
                    {offBusy ? (
                      <Loader2 className="mr-2 h-5 w-5 animate-spin" />
                    ) : (
                      <ClipboardCheck className="mr-2 h-5 w-5" />
                    )}
                    Run offline CHECK
                  </Button>
                  {!offlineReady && <p className="text-xs text-amber-700">Upload both images to enable the check.</p>}
                  <div className="border-t border-slate-200 pt-4">
                    {resultsBlock(offView, offBusy, offError, 'offline-results', 'No offline check run yet.')}
                  </div>
                </div>
              )}

              {setupLeftPanel === 'reports' && (
                <div className="space-y-4">
                  <div className="space-y-2 border-b border-slate-200 pb-4" data-testid="report-folder">
                    <Label htmlFor="report-dir">Report folder</Label>
                    <Input
                      id="report-dir"
                      className="h-10 font-mono text-xs"
                      placeholder={reportDirDefault || 'Default report folder'}
                      value={reportDir}
                      onChange={(e) => setReportDir(e.target.value)}
                    />
                    <div className="flex gap-2">
                      <Button
                        variant="outline"
                        className="flex-1"
                        disabled={browseBusy}
                        onClick={() => void browseReportDir()}
                      >
                        {browseBusy ? (
                          <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                        ) : (
                          <FolderOpen className="mr-2 h-4 w-4" />
                        )}
                        Browse…
                      </Button>
                      <div className="flex-1">
                        <SaveButton
                          state={reportDirSaveState}
                          label="Save"
                          onClick={() => void saveReportDir(reportDir.trim() || null)}
                        />
                      </div>
                    </div>
                    {reportDirError && <p className="text-xs text-red-600">{reportDirError}</p>}
                    <button
                      type="button"
                      className="text-xs font-semibold text-teal-600 underline hover:text-teal-800"
                      onClick={() => void saveReportDir(null)}
                    >
                      Use default
                    </button>
                    <p className="break-all text-xs text-muted-foreground">
                      Saved as {REPORT_STRUCTURE}
                    </p>
                  </div>
                  <div className="space-y-2 border-b border-slate-200 pb-4" data-testid="result-images-folder">
                    <Label htmlFor="result-dir">Result images folder</Label>
                    <Input
                      id="result-dir"
                      className="h-10 font-mono text-xs"
                      placeholder={resultDirDefault || 'Default result images folder'}
                      value={resultDir}
                      onChange={(e) => setResultDir(e.target.value)}
                    />
                    <div className="flex gap-2">
                      <Button
                        variant="outline"
                        className="flex-1"
                        disabled={resultBrowseBusy}
                        onClick={() => void browseResultDir()}
                      >
                        {resultBrowseBusy ? (
                          <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                        ) : (
                          <FolderOpen className="mr-2 h-4 w-4" />
                        )}
                        Browse…
                      </Button>
                      <div className="flex-1">
                        <SaveButton
                          state={resultDirSaveState}
                          label="Save"
                          onClick={() => void saveResultDir(resultDir.trim() || null)}
                        />
                      </div>
                    </div>
                    {resultDirError && <p className="text-xs text-red-600">{resultDirError}</p>}
                    <button
                      type="button"
                      className="text-xs font-semibold text-teal-600 underline hover:text-teal-800"
                      onClick={() => void saveResultDir(null)}
                    >
                      Use default
                    </button>
                    <p className="break-all text-xs text-muted-foreground">
                      Latest annotated images, overwritten every run: code_result.jpg and thread_result.jpg
                    </p>
                  </div>
                  <div>
                    <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Report lookup</p>
                    <p className="mt-1 text-xs text-muted-foreground">
                      Find inspection PDFs saved at CHECK time by the decoded 2D code (part number).
                    </p>
                  </div>
                  <div className="space-y-1">
                    <Label htmlFor="report-part">Part number</Label>
                    <Input
                      id="report-part"
                      className="h-11"
                      placeholder="Enter decoded number"
                      value={reportPart}
                      onChange={(e) => setReportPart(e.target.value)}
                      onKeyDown={(e) => e.key === 'Enter' && void lookupReports()}
                    />
                  </div>
                  <Button
                    className="w-full"
                    disabled={reportLookupState === 'loading' || !reportPart.trim()}
                    onClick={() => void lookupReports()}
                  >
                    {reportLookupState === 'loading' ? (
                      <>
                        <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                        Searching…
                      </>
                    ) : (
                      <>
                        <Search className="mr-2 h-4 w-4" />
                        Find reports
                      </>
                    )}
                  </Button>
                  {reportLookupError && <p className="text-sm text-red-600">{reportLookupError}</p>}
                  {reportLookupState === 'done' && (
                    <div className="space-y-2 border-t border-slate-200 pt-4" data-testid="lookup-results">
                      <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                        {reportLookupResults.length} result{reportLookupResults.length === 1 ? '' : 's'}
                      </p>
                      {reportLookupResults.map(reportCard)}
                    </div>
                  )}

                  <div className="space-y-2 border-t border-slate-200 pt-4" data-testid="recent-reports">
                    <div className="flex items-center justify-between">
                      <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Recent</p>
                      <Button
                        size="sm"
                        variant="ghost"
                        className="h-8 px-2"
                        title="Refresh"
                        aria-label="Refresh recent reports"
                        onClick={() => void loadRecentReports()}
                      >
                        <RefreshCw className={`h-4 w-4 ${recentState === 'loading' ? 'animate-spin' : ''}`} />
                      </Button>
                    </div>
                    {recentState === 'error' && <p className="text-sm text-red-600">{recentError}</p>}
                    {recentState !== 'error' && recentReports.length === 0 && (
                      <p className="text-sm text-muted-foreground">
                        {recentState === 'loading' ? 'Loading…' : 'No reports saved yet.'}
                      </p>
                    )}
                    {recentReports.map(reportCard)}
                  </div>
                </div>
              )}
            </SidePanel>

            {renderFeeds()}

            <SidePanel
              side="right"
              tabs={[
                { id: 'detection', label: 'Detection' },
                { id: 'hercules', label: 'Hercules' },
              ]}
              active={setupRightPanel}
              onTabChange={(id) => setSetupRightPanel(id as 'detection' | 'hercules')}
            >
              {setupRightPanel === 'hercules' ? (
                <div className="space-y-4">
                  <div>
                    <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                      Hercules client link
                    </p>
                    <p className="mt-1 text-xs text-muted-foreground">
                      This application opens a TCP port and waits. Hercules connects as a client, then exchanges the
                      strings configured below. Results appear on the INSPECTION screen like a manual CHECK.
                    </p>
                  </div>
                  <div className="rounded-lg border border-slate-200 bg-slate-50 p-3">
                    <div className="flex items-center justify-between">
                      <Label className="normal-case text-slate-800" htmlFor="hercules-enabled">
                        Accept Hercules connections
                      </Label>
                      <Switch
                        id="hercules-enabled"
                        aria-label="Accept Hercules connections"
                        checked={herculesConfig.enabled}
                        onCheckedChange={(v) => setHerculesConfig((c) => ({ ...c, enabled: v }))}
                      />
                    </div>
                  </div>
                  <div className={`space-y-3 ${!herculesConfig.enabled ? 'pointer-events-none opacity-40' : ''}`}>
                    <div className="space-y-1">
                      <Label htmlFor="hercules-bind_host">Listen address</Label>
                      <Input
                        id="hercules-bind_host"
                        className="h-10"
                        value={herculesConfig.bind_host}
                        disabled={!herculesConfig.enabled}
                        onChange={(e) => setHerculesConfig((c) => ({ ...c, bind_host: e.target.value }))}
                      />
                      <p className="text-xs text-muted-foreground">
                        Address this app binds on. Use 0.0.0.0 so Hercules on another PC can connect; 127.0.0.1 for
                        local-only.
                      </p>
                    </div>
                    <div className="space-y-1">
                      <Label htmlFor="hercules-port">Listen port</Label>
                      <Input
                        id="hercules-port"
                        type="number"
                        min={1}
                        max={65535}
                        step={1}
                        className="h-10"
                        value={herculesConfig.port}
                        disabled={!herculesConfig.enabled}
                        onChange={(e) =>
                          setHerculesConfig((c) => ({
                            ...c,
                            port: Math.min(65535, Math.max(1, parseInt(e.target.value, 10) || 1)),
                          }))
                        }
                      />
                      <p className="text-xs text-muted-foreground">
                        In Hercules, connect as TCP client to this PC&apos;s IP and this port.
                      </p>
                    </div>
                    <div className="space-y-3 border-t border-slate-200 pt-3">
                      <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                        Protocol strings
                      </p>
                      {HERCULES_FIELDS.map(({ key, label, help }) => (
                        <div key={key} className="space-y-1">
                          <Label htmlFor={`hercules-${key}`}>{label}</Label>
                          <Input
                            id={`hercules-${key}`}
                            className="h-10 font-mono"
                            value={herculesConfig[key]}
                            disabled={!herculesConfig.enabled}
                            onChange={(e) => setHerculesConfig((c) => ({ ...c, [key]: e.target.value }))}
                          />
                          {help && <p className="text-xs text-muted-foreground">{help}</p>}
                        </div>
                      ))}
                      <p className="text-xs text-muted-foreground">
                        Flow: Hercules sends &quot;{herculesConfig.ready_expect || '…'}&quot; → station replies &quot;
                        {herculesConfig.ready_reply || '…'}&quot; (both cameras live) / &quot;
                        {herculesConfig.not_ready_reply || '…'}&quot; → Hercules sends &quot;
                        {herculesConfig.scan_expect || '…'}&quot; → station replies the decoded 2D number / &quot;
                        {herculesConfig.scan_fail_reply || '…'}&quot; → Hercules sends &quot;
                        {herculesConfig.thread_expect || '…'}&quot; → station replies &quot;
                        {herculesConfig.thread_ok_reply || '…'}&quot; / &quot;{herculesConfig.thread_nok_reply || '…'}
                        &quot; and writes the PDF report. On failure: &quot;{herculesConfig.error_reply || '…'}&quot;.
                      </p>
                    </div>
                  </div>
                  <SaveButton
                    state={herculesSaveState}
                    error={herculesSaveError}
                    label="Save Hercules settings"
                    onClick={() => void saveHerculesConfig()}
                  />
                  <div
                    className="space-y-1 rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs"
                    data-testid="hercules-status"
                  >
                    <p className="font-semibold uppercase tracking-wide text-muted-foreground">Status</p>
                    <p>
                      {herculesStatus?.listening
                        ? `Waiting for Hercules on ${herculesStatus.bind_host}:${herculesStatus.port}`
                        : herculesStatus?.enabled
                          ? 'Not listening'
                          : herculesStatus
                            ? 'Disabled'
                            : 'Status unavailable'}
                    </p>
                    <p>
                      Hercules client:{' '}
                      {herculesStatus?.client_connected ? herculesStatus.client_addr || 'connected' : 'none'}
                    </p>
                    <p>Cameras: {liveCount}/2 live</p>
                    {herculesStatus?.last_error && <p className="text-red-600">{herculesStatus.last_error}</p>}
                    {herculesStatus?.last_event && (
                      <p className="text-muted-foreground">
                        Last: {herculesStatus.last_event.kind}
                        {herculesStatus.last_event.message ? ` "${herculesStatus.last_event.message}"` : ''}
                        {herculesStatus.last_event.reply ? ` → ${herculesStatus.last_event.reply}` : ''}
                      </p>
                    )}
                  </div>
                </div>
              ) : (
                <div className="space-y-4">
                  <div className="space-y-3">
                    <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                      Thread detection
                    </p>
                    {DETECTION_FIELDS.map(({ key, label, step, integer, help }) => (
                      <div key={key} className="space-y-1">
                        <Label className="normal-case" htmlFor={`param-${key}`}>
                          {label}
                        </Label>
                        <Input
                          id={`param-${key}`}
                          type="number"
                          step={step}
                          className="h-9"
                          value={Number.isFinite(params[key]) ? params[key] : 0}
                          onChange={(e) => {
                            const v = integer ? parseInt(e.target.value, 10) : parseFloat(e.target.value);
                            setParams((p) => ({ ...p, [key]: Number.isFinite(v) ? v : 0 }));
                          }}
                        />
                        <p className="text-xs text-muted-foreground">{help}</p>
                      </div>
                    ))}
                  </div>
                  <Button variant="outline" className="w-full" onClick={() => void resetParamsToDefaults()}>
                    <RotateCcw className="mr-2 h-4 w-4" />
                    Reset to defaults
                  </Button>
                  {paramsNote && <p className="text-center text-xs text-amber-700">{paramsNote}</p>}
                  <SaveButton
                    state={paramsSaveState}
                    error={paramsSaveError}
                    label="Save detection params"
                    onClick={() => void saveDetectionParams()}
                  />
                </div>
              )}
            </SidePanel>
          </>
        )}
      </div>

      <Dialog open={showBypassDialog} onOpenChange={setShowBypassDialog}>
        <DialogContent className="mx-4 sm:max-w-md">
          <DialogHeader>
            <DialogTitle>{bypassTarget ? 'Turn ON 2D reader bypass' : 'Turn OFF 2D reader bypass'}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            {bypassTarget
              ? 'The 2D code camera will not be used. The operator enters a job number for every part; reports are filed under the job number.'
              : 'The 2D code camera will read the Data Matrix again for every part.'}{' '}
            Enter the SETUP password to confirm.
          </p>
          <div className="space-y-1">
            <Label className="normal-case" htmlFor="bypass-password">
              Password
            </Label>
            <Input
              id="bypass-password"
              type="password"
              className="h-11"
              placeholder="Enter password"
              autoFocus
              value={bypassPassword}
              onChange={(e) => setBypassPassword(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && void submitBypass()}
            />
          </div>
          {bypassError && <p className="text-sm text-red-600">{bypassError}</p>}
          <DialogFooter className="gap-2 sm:gap-0">
            <Button variant="outline" onClick={() => setShowBypassDialog(false)}>
              Cancel
            </Button>
            <Button onClick={() => void submitBypass()} disabled={!bypassPassword || bypassBusy}>
              {bypassTarget ? 'Turn ON' : 'Turn OFF'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={showAuthDialog} onOpenChange={setShowAuthDialog}>
        <DialogContent className="mx-4 sm:max-w-md">
          <DialogHeader>
            <DialogTitle>SETUP Authentication</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            Enter password to access ROIs, offline test, reports, detection and Hercules settings.
          </p>
          <div className="space-y-1">
            <Label className="normal-case" htmlFor="setup-password">
              Password
            </Label>
            <Input
              id="setup-password"
              type="password"
              className="h-11"
              placeholder="Enter password"
              autoFocus
              value={authPassword}
              onChange={(e) => setAuthPassword(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && void handleLogin()}
            />
          </div>
          {authError && <p className="text-sm text-red-600">{authError}</p>}
          <DialogFooter className="gap-2 sm:gap-0">
            <Button variant="outline" onClick={() => setShowAuthDialog(false)}>
              Cancel
            </Button>
            <Button onClick={() => void handleLogin()} disabled={!authPassword.trim() || authBusy}>
              Login
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <SuccessDialog open={showRoiSavedDialog} onOpenChange={setShowRoiSavedDialog} title="ROIs saved">
        2D code and thread regions were saved successfully.
      </SuccessDialog>

      <SuccessDialog open={showParamsSavedDialog} onOpenChange={setShowParamsSavedDialog} title="Detection parameters saved">
        Thread detection settings were saved successfully.
      </SuccessDialog>

      <SuccessDialog open={showReportDirSaved} onOpenChange={setShowReportDirSaved} title="Report folder saved">
        <p>New PDF reports will be saved to:</p>
        <p className="mt-1 break-all font-mono text-xs">{reportDir || reportDirDefault || 'the default folder'}</p>
      </SuccessDialog>

      <SuccessDialog open={showResultDirSaved} onOpenChange={setShowResultDirSaved} title="Result images folder saved">
        <p>The latest result images will be saved to:</p>
        <p className="mt-1 break-all font-mono text-xs">{resultDir || resultDirDefault || 'the default folder'}</p>
      </SuccessDialog>

      <SuccessDialog open={showPasswordChanged} onOpenChange={setShowPasswordChanged} title="Password updated">
        SETUP password updated successfully.
      </SuccessDialog>

      <SuccessDialog open={savedFrame !== null} onOpenChange={(o) => !o && setSavedFrame(null)} title="Frame saved">
        <p>{savedFrame ? `${ROLE_META[savedFrame.role].short} camera frame saved to:` : ''}</p>
        <p className="mt-1 break-all font-mono text-xs">{savedFrame?.path}</p>
      </SuccessDialog>

      <Dialog open={showChangePassword} onOpenChange={setShowChangePassword}>
        <DialogContent className="mx-4 sm:max-w-md">
          <DialogHeader>
            <DialogTitle>Change SETUP password</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            This password is required to open the SETUP tab. Minimum 6 characters for the new password.
          </p>
          <div className="space-y-3">
            <div className="space-y-1">
              <Label className="normal-case">Current password</Label>
              <Input
                type="password"
                className="h-11"
                placeholder="Enter current password"
                value={oldPassword}
                onChange={(e) => setOldPassword(e.target.value)}
              />
            </div>
            <div className="space-y-1">
              <Label className="normal-case">New password</Label>
              <Input
                type="password"
                className="h-11"
                placeholder="Enter new password"
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
              />
            </div>
            <div className="space-y-1">
              <Label className="normal-case">Confirm new password</Label>
              <Input
                type="password"
                className="h-11"
                placeholder="Re-enter new password"
                value={confirmPassword}
                onChange={(e) => setConfirmPassword(e.target.value)}
                onKeyDown={(e) => e.key === 'Enter' && void handleChangePassword()}
              />
            </div>
            {changePasswordError && <p className="text-sm font-medium text-red-600">{changePasswordError}</p>}
          </div>
          <DialogFooter className="gap-2 sm:gap-0">
            <Button variant="outline" onClick={() => setShowChangePassword(false)}>
              Cancel
            </Button>
            <Button
              onClick={() => void handleChangePassword()}
              disabled={!oldPassword || !newPassword || !confirmPassword}
            >
              Update password
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
