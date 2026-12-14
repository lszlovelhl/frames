// 帧间前端 API 封装
// 同源相对路径：生产（后端 serve dist）与多端部署下无 CORS 问题
export const BASE = "";

/** 带上登录态：标注要记录是谁打的点，否则全记成 anonymous。 */
function authHeader(): Record<string, string> {
  try {
    const raw = localStorage.getItem("frames_auth_v1");
    const token = raw ? (JSON.parse(raw) as { token?: string }).token : "";
    return token ? { Authorization: `Bearer ${token}` } : {};
  } catch {
    return {};
  }
}

/** 把可选参数拼成查询串，空值直接丢掉。 */
function qs(params: Record<string, string | number | null | undefined>): string {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== "") sp.set(k, String(v));
  }
  const str = sp.toString();
  return str ? `?${str}` : "";
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`${BASE}${path}`, {
    // 外网隧道前面有一道访问口令（HTTP Basic），XHR 必须显式带上凭证才会重放
    credentials: "include",
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...authHeader(),
      ...(init?.headers as Record<string, string> | undefined),
    },
  });
  if (!resp.ok) {
    const body = await resp.json().catch(() => null);
    const detail = body?.detail;
    const message =
      typeof detail === "string"
        ? detail
        : (detail?.message as string | undefined) || `请求失败 ${resp.status}`;
    const err = new Error(message) as Error & { code?: string; balance_points?: number; required_points?: number };
    if (detail && typeof detail === "object") {
      err.code = detail.code;
      err.balance_points = detail.balance_points;
      err.required_points = detail.required_points;
    }
    throw err;
  }
  return resp.json() as Promise<T>;
}

export interface VideoCreatePayload {
  platform?: string;
  platform_video_id?: string;
  url?: string;
  title?: string;
  author_name?: string;
  tags?: string[];
  category_guess?: string;
  stats_snapshot?: Record<string, unknown>;
  subtitle_text?: string;
}

export interface VideoMedia {
  video_path: string | null;
  video_url: string | null;
  /** A+B 素材保留策略：auto / keep_preview / keep_full */
  media_policy?: "auto" | "keep_preview" | "keep_full" | null;
  /** 原片是否已完成清理（auto 删原片留音轨 / keep_preview 删原片留 preview.mp4） */
  cleaned?: boolean;
  cleaned_at?: string | null;
  /** 清理时抽取的 128k aac 音轨相对 /media 地址（供将来 demucs 等使用） */
  audio_track_url?: string | null;
  has_transcript: boolean;
  transcript_segments: number;
  frames: number;
  bpm: number | null;
  bgm_ok: boolean;
  bgm_path: string | null;
  bgm_url: string | null;
  media_status: string;
  truncated?: boolean;
  truncated_to_duration_ms?: number | null;
}

export interface VideoDetail {
  transcript_text: string;
  transcript_segments: Array<{ start: number; end: number; text: string }>;
  frames: FrameInfo[];
  meta: Record<string, unknown>;
  audio: Record<string, unknown>;
}

export interface FrameInfo {
  seq: number;
  time_ms: number;
  start_ms: number;
  end_ms: number;
  url: string | null;
  desc?: string;
  style?: string;
  emotion?: string;
  text_overlay?: string;
}

export interface VideoItem {
  id: string;
  platform: string;
  url: string;
  title: string;
  author_name: string | null;
  author_id: string | null;
  author_avatar: string | null;
  author_fans: number | null;
  author_likes: number | null;
  cover_url: string | null;
  duration_ms: number | null;
  publish_time: string | null;
  tags: string[];
  stats_snapshot: Record<string, number>;
  stats_updated_at: string | null;
  category_guess: string | null;
  created_at: string;
  subtitle_source: string;
  media?: VideoMedia | null;
  latest_analysis?: { id: string; status: string; current_layer: number; summary: Record<string, unknown> } | null;
}

export interface PeerCompareProfile {
  title: string;
  segment_count: number;
  duration_s: number;
  video_duration_s: number;
  coverage_pct: number;
  density_per_min: number;
  avg_segment_s: number;
  phase_pct: Record<string, number>;
  role_sequence: string[];
  missing: string[];
  peak_at_pct: number | null;
  has_turn: boolean;
  has_cta: boolean;
  elements: {
    total: number;
    coverage: Array<{ element: string; count: number; pct: number }>;
    gaps: string[];
  };
  data_quality: string[];
}

export interface PeerCompareResult {
  mine: PeerCompareProfile;
  peer: PeerCompareProfile;
  dimensions: Array<{
    key: string;
    label: string;
    mine: number;
    peer: number;
    unit: string;
    verdict: string;
    diff: number | null;
  }>;
  suggestions: Array<{ dimension: string; action: string; why: string }>;
  compliance: { mode: string; note: string };
}

export interface AnnotationItem {
  id: string;
  kind: string;
  t_ms: number;
  note: string | null;
  annotator: string;
  created_at: string | null;
}

export interface AnnotationsResult {
  items: AnnotationItem[];
  duration_ms: number;
  /** 这条片子有没有段落结构；没有就定位不出回看窗口 */
  has_structure: boolean;
  segments: number;
  stats: {
    count: number;
    by_kind: Record<string, number>;
    enough_for_eval: boolean;
    first_ms: number | null;
    last_ms: number | null;
  };
}

export interface ZoomWindowItem {
  start_ms: number;
  end_ms: number;
  duration_ms: number;
  rule: string;
  rules: string[];
  label: string;
  priority: number;
  frames: number;
  fps: number;
  reasons: string[];
  evidence: Array<Record<string, unknown>>;
}

export interface ZoomWindowsResult {
  windows: ZoomWindowItem[];
  window_count: number;
  zoom_frames: number;
  baseline_frames: number;
  saving_pct: number;
  coverage_ms: number;
  coverage_pct: number;
  min_fps: number;
  duration_ms: number;
  title: string;
  missing: string[];
  signals: Record<string, unknown>;
}

export interface BlueprintBlock {
  seq: number;
  role: string;
  title: string;
  start_ms: number;
  end_ms: number;
  start: string;
  duration_ms: number;
  duration_pct: number;
  purpose: string;
  key_line: string;
  closing_line: string;
  sentence_count: number;
  sentence_density: number;
  merged_from: number;
}

export interface BlueprintResult {
  analysis_id: string;
  status: string;
  video: {
    id: string;
    title: string;
    platform: string;
    author: string;
    cover: string;
    duration_ms: number;
    duration: string;
  } | null;
  verdict: {
    one_liner: string;
    genre: string;
    audience: string;
    duration: string;
    turns: number;
    emotion_peak: { at: string; ms: number; line: string } | null;
    sentence_count: number;
    segment_count: number;
  };
  hook: {
    start: string;
    window_ms: number;
    quote: string;
    visual: string;
    text_overlay: string;
    hook_type: string;
    pattern: string;
    why: string;
  };
  skeleton: BlueprintBlock[];
  pacing: {
    has_data: boolean;
    reliable?: boolean;
    cut_count: number;
    avg_shot_ms: number | null;
    avg_shot: string;
    fast_cut_count: number;
    fast_cuts: { at: string; ms: number; span_ms: number }[];
    cut_per_minute: number;
    pace_label: string;
    note: string;
  };
  reusable: {
    hooks: { name: string; type: string; pattern: string }[];
    copies: { type: string; pattern: string; example: string }[];
    quotes: { text: string; rewrite: string }[];
  };
  data: {
    platform: string;
    items: { key: string; label: string; value: number }[];
    has_data: boolean;
    note: string;
  };
  gaps: string[];
  internal: {
    quality: {
      passed: boolean;
      score: number | null;
      threshold: number | null;
      critical_failed: string[];
      failed_checks: { key: string; label: string }[];
    };
    verbatim_rate: number | null;
    verdict_count: number;
    warnings: string[];
  };
  share_line: string;
}

export interface VideoStatsComment {
  comment_id: string;
  user_name: string;
  user_avatar: string | null;
  content: string;
  like_count: number;
  reply_count: number;
  is_top: boolean;
}

export interface VideoStatsView {
  baseline: Record<string, number>;
  baseline_at: string | null;
  latest: Record<string, number>;
  updated_at: string | null;
  diff: Record<string, number>;
  author: { name: string | null; avatar: string | null; fans: number | null; likes: number | null };
  comments: VideoStatsComment[];
  warnings: string[];
}

export interface VideoStatsHistoryPoint {
  fetched_at: string;
  view_count: number | null;
  like_count: number | null;
  collect_count: number | null;
  share_count: number | null;
  comment_count: number | null;
  danmaku_count: number | null;
  coin_count: number | null;
  /** baseline=与基准时刻对齐的首点；latest=末点；其余为 null */
  phase: "baseline" | "latest" | null;
}

export interface VideoStatsHistoryView {
  video_id: string;
  platform: string;
  baseline: Record<string, number>;
  baseline_at: string | null;
  latest: Record<string, number>;
  updated_at: string | null;
  /** 可绘制时序维度（平台不支持的指标不会出现，如抖音 view_count） */
  series_keys: string[];
  points: VideoStatsHistoryPoint[];
}

export interface LayerInfo {
  layer: number;
  role_view: string;
  content: Record<string, unknown>;
  model: string | null;
  prompt_version: string | null;
  confidence: number | null;
  raw_response: string | null;
  segments?: SegmentInfo[];
  notes?: NoteInfo[];
  elements?: ElementInfo[];
}

export interface SegmentInfo {
  seq: number;
  type: string;
  title: string | null;
  start_ms: number;
  end_ms: number;
  hook_point: boolean;
  payoff_point: boolean;
  emotion_level: number | null;
  summary: string | null;
  /** 结构标注（后端推导）：叙事角色 钩子/铺垫/推进/转折/高潮/落点 */
  role?: string | null;
  /** 阶段色带：开场/展开/转折/高潮/收束 */
  phase?: string | null;
  /** 占全片时长比例 0~1 */
  ratio?: number | null;
  /** 角色判定依据（hover 提示） */
  role_hint?: string | null;
}

export interface NoteInfo {
  note_type: string;
  start_ms: number;
  end_ms: number;
  role_view: string;
  content: string;
  confidence: number | null;
}

export interface ElementInfo {
  id: string;
  category: string;
  name: string;
  description: string | null;
  formula: string | null;
  mechanism: string | null;
  imagination: string | null;
  usage_steps: string | null;
  confidence: number | null;
  role_view: string;
  evidence: Array<{ seg?: number; quote?: string }>;
  status: string;
}

export interface ElementItem extends ElementInfo {
  analysis_id: string | null;
  source_type: string;
  usage_count?: number;
  tags: string[];
  created_at: string | null;
  updated_at: string | null;
  video?: {
    id: string;
    title: string;
    platform: string;
    author_name: string | null;
    category_guess?: string | null;
  } | null;
  slots?: Array<{
    seq: number;
    slot_role: string;
    method_code: string;
    position_ratio_start: number;
    position_ratio_end: number;
    duration_ratio: number;
    expected_function: string;
    swap_alternatives: string[];
  }>;
}

export interface ElementListResp {
  total: number;
  status_counts: Record<string, number>;
  items: ElementItem[];
}

export interface UsedElementRef {
  id: string;
  category: string;
  name: string;
  status: string;
}

export interface ProductInfo {
  id: string;
  industry: string;
  category_tags: string[];
  brand: string;
  name: string;
  series: string | null;
  headline: string;
  price_range: string | null;
  specs: Array<{ k: string; v: string }>;
  selling_points: Array<{ title: string; detail: string }>;
  source?: string;
  updated_at?: string | null;
}

export interface ProductAutofill {
  series: string;
  headline: string;
  price_range: string;
  category_tags: string[];
  specs: Array<{ k: string; v: string }>;
  selling_points: Array<{ title: string; detail: string }>;
}

export interface UsedProductRef {
  id: string;
  brand: string;
  name: string;
  industry: string;
}

export interface CreationItem {
  id: string;
  title: string;
  platform: string | null;
  intent: string | null;
  status: string;
  core_elements: Array<{ element_id: string; role?: string; order?: number }>;
  created_at: string | null;
  updated_at: string | null;
}

export interface GuideTrace {
  kind: "element" | "product";
  name: string;
  label?: string;
  time?: string;
}

/** 创作指南「参考依据」章的聚合条目：跨章 trace 去重 + 标注来源章节 */
export interface CreationSourceItem {
  kind: "element" | "product";
  name: string;
  label?: string;
  time?: string;
  chapters?: string[];
}

export interface GuideChapter {
  asset: "brief" | "strategy" | "script" | "shooting" | "editing" | "publish" | "checklist" | "sources";
  title: string;
  text?: string;
  trace?: GuideTrace[];
}

export interface GuidePreviewResult {
  title: string;
  chapters: GuideChapter[];
  model?: string;
  usage?: unknown;
}

export interface CreationAssetView {
  id: string;
  asset_type: string;
  role_view: string;
  content: {
    text?: string;
    title?: string;
    trace?: GuideTrace[];
    items?: CreationSourceItem[];
  };
  parent_id?: string | null;
  version?: number;
  created_at: string | null;
}

export interface CreationDetail extends CreationItem {
  assets: CreationAssetView[];
}

/** 发布回流：创作项目上线平台的登记 + 可选手填回流数据 */
export interface CreationPublishItem {
  id: string;
  creation_id: string;
  publish_platform: string;
  publish_url: string | null;
  published_at: string | null;
  stats: Record<string, unknown>;
  stats_fetched_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

/** 元素演化版本：母版派生/换壳/组合等一次变更 */
export interface ElementVersionEntry {
  id: string;
  version_seq: number;
  change_kind: string;
  new_formula: string | null;
  note: string | null;
  used_by_creation_id: string | null;
  used_by_creation_title: string | null;
  created_at: string | null;
}

export interface AnalysisResult {
  id: string;
  video_id: string;
  status: string;
  current_layer: number;
  ai_confidence: number | null;
  reviewed_by_user: boolean | null;
  full_script?: string;
  full_script_body?: string;
  storyboard?: Array<{
    seg: number;
    start_s: number;
    end_s: number;
    shots: string[];
    overlay: string;
    dynamics: string;
  }>;
  summary: Record<string, unknown>;
  meta: Record<string, unknown>;
  layers: LayerInfo[];
  video?: VideoItem;
}

/** 拆解任务进度（常驻进度面板数据源，来自 /api/analyses/active） */
export interface AnalysisJobItem {
  analysis_id: string;
  video_id: string;
  title: string;
  platform: string;
  cover_url: string | null;
  duration_ms: number | null;
  status: string;
  current_layer: number;
  progress: {
    stage: string | null;
    message: string;
    layer: number | null;
    pct: number;
    updated_at: string | null;
  };
  model: string | null;
  failed_layers: number | null;
  created_at: string | null;
  finished_at: string | null;
}

export interface BatchAnalyseResult {
  queued: Array<{ url: string; video_id: string; analysis_id: string; title: string }>;
  skipped: Array<{ url: string; reason: string }>;
  state: AnalysisJobItem[];
}

export type PlatformAuthStatus = "none" | "imported" | "valid" | "expired";

export interface PlatformStatus {
  platform: string;
  label: string;
  login_url: string;
  need_login: boolean;
  downloadable: boolean;
  status: PlatformAuthStatus;
  note: string;
  last_success_at: string | null;
  last_fail_at: string | null;
  updated_at: string | null;
  has_cookie: boolean;
}

export interface AiUsageAgg {
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cost_cny: number;
}

export interface AiUsageSummary {
  total: AiUsageAgg;
  today: AiUsageAgg;
  by_alias: Array<AiUsageAgg & { alias: string }>;
}

export interface AiUsageRecentItem {
  id: string;
  scene: string | null;
  provider: string | null;
  alias: string;
  model: string | null;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cost_cny: number;
  ok: boolean;
  error: string | null;
  ref_type: string | null;
  ref_id: string | null;
  created_at: string | null;
}

export interface AiModelInfo {
  id: string;
  kind: string;
  label?: string;
  provider: string;
  provider_name: string;
}

export type ProviderBalanceStatus = "ok" | "low" | "unknown" | "no_key";

export interface AiProviderCard {
  key: string;
  name: string;
  base_url: string;
  api_key_set: boolean;
  api_key_masked: string;
  models: Array<{ id: string; kind: string; label?: string }>;
  priority: number;
  enabled: boolean;
  brand_color: string | null;
  logo_url: string | null;
  topup_url: string | null;
  balance_cny: number | null;
  balance_checked_at: string | null;
  balance_manual: boolean;
  balance_warn_threshold: number;
  balance_status: ProviderBalanceStatus;
  warn?: string;
  usage: AiUsageAgg;
  today: { calls: number; cost_cny: number };
  created_at: string | null;
}

export interface ProviderListResp {
  items: AiProviderCard[];
  templates: AiProviderCard[];
}

export interface ProviderUsageDetail {
  provider: AiProviderCard;
  total: AiUsageAgg;
  today: AiUsageAgg;
  by_model: Array<{ alias: string; model: string; calls: number; total_tokens: number; cost_cny: number }>;
  recent: AiUsageRecentItem[];
}

// ---- 提示词模板 ----
export interface PromptCodeSummary {
  code: string;
  name: string;
  layer: number | null;
  role_scope: string[];
  platform_scope: string[];
  version_count: number;
  active_version: number | null;
  active_status: string;
  updated_at: string | null;
}

export interface PromptVersionItem {
  id: string;
  version: number;
  status: string;
  name: string;
  content: string;
  updated_at: string | null;
}

export interface PromptDetail {
  code: string;
  name: string;
  layer: number | null;
  versions: PromptVersionItem[];
}

// ---- 点数计费 ----
export interface BillingAccountResp {
  /** 计费模式：enforced=强制计费；free=免计费模式（放开点数校验，仅记用量） */
  billing?: {
    enforced: boolean;
    mode: "free" | "enforced";
    free_used_points: number;
    note: string;
  };
  account: {
    id: string;
    balance_points: number;
    total_recharged_points: number;
    total_consumed_points: number;
    free_claimed: boolean;
    today_consumed: number;
    daily_limit: number;
  };
  packages: Array<{ key: string; name: string; points: number; amount_cny: number }>;
  action_points: Array<{ action: string; points: number }>;
  recent_transactions: Array<{
    id: string;
    type: string;
    action: string;
    points: number;
    amount_cny: number | null;
    ref_type: string | null;
    note: string | null;
    created_at: string | null;
  }>;
}

export interface QualityOverviewItem {
  job_id: string;
  video_id: string;
  status: string;
  script_score: number | null;
  lib_total: number;
  lib_draft: number;
  lib_avg: number | null;
  overall: { score: number; draft: boolean; checked: number } | null;
}

export interface QrLoginState {
  session_id: string;
  status: string;
  phase?: "qr" | "scanned" | "verify" | "success" | "expired";
  hint?: string;
  verify_kind?: "sms" | "slider" | "unknown" | null;
  headed?: boolean;
  escalated?: boolean;
  platform?: string;
  qr_image?: string;
  save_login_clicked?: boolean | null;
}

export const api = {
  health: () => request<{ database: string }>("/api/health/db"),
  models: () => request<{ items: AiModelInfo[]; configured: boolean }>("/api/ai/models"),
  createVideo: (payload: VideoCreatePayload) => request<VideoItem & { has_subtitle?: boolean }>("/api/videos", { method: "POST", body: JSON.stringify(payload) }),
  listVideos: () => request<{ videos: VideoItem[] }>("/api/videos"),
  runAnalysis: (videoId: string, model = "pro", targetLayers = 5) =>
    request<AnalysisResult>(`/api/videos/${videoId}/analyse`, { method: "POST", body: JSON.stringify({ model, target_layers: targetLayers }) }),
  /** 批量提交拆解：提交即返回，进度由 activeAnalyses 轮询（切视图/切应用不丢） */
  batchAnalyse: (urls: string[], targetLayers = 5, withBgm = true) =>
    request<BatchAnalyseResult>("/api/videos/batch-analyse", {
      method: "POST",
      body: JSON.stringify({ urls, target_layers: targetLayers, with_bgm: withBgm }),
    }),
  /** 进行中 + 最近完成的拆解任务（常驻进度面板） */
  activeAnalyses: () => request<{ items: AnalysisJobItem[] }>("/api/analyses/active"),
  /** 拆解质量总览：每条任务的成稿分与元素库覆盖情况 */
  qualityOverview: () => request<{ items: QualityOverviewItem[] }>("/api/analyses/quality-overview"),

  /** 同行结构对标：两条已拆解视频比结构，不产出可替换文案 */
  comparePeer: (analysisId: string, peerId: string) =>
    request<PeerCompareResult>(
      `/api/analyses/${analysisId}/compare?peer=${encodeURIComponent(peerId)}`,
    ),
  /** 人工基准标注：钩子/转折/高潮/落点，供回看窗口算命中率 */
  listAnnotations: (analysisId: string) =>
    request<AnnotationsResult>(`/api/analyses/${analysisId}/annotations`),
  addAnnotation: (analysisId: string, body: { kind: string; t_ms: number; note?: string }) =>
    request<{ id: string; kind: string; t_ms: number; duplicated: boolean }>(
      `/api/analyses/${analysisId}/annotations`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  deleteAnnotation: (annotationId: string) =>
    request<{ ok: boolean }>(`/api/annotations/${annotationId}`, { method: "DELETE" }),
  /** 建议回看窗口：纯规则定位值得看画面的几秒，零模型调用 */
  zoomWindows: (analysisId: string, maxWindows = 5) =>
    request<ZoomWindowsResult>(
      `/api/analyses/${analysisId}/zoom?max_windows=${maxWindows}`,
    ),
  getAnalysis: (analysisId: string) => request<AnalysisResult>(`/api/analyses/${analysisId}`),
  /** 拆解蓝图：一页式（钩子/骨架/节奏/可复用/数据），段数硬上限 6 */
  getBlueprint: (analysisId: string) =>
    request<BlueprintResult>(`/api/analyses/${analysisId}/blueprint`),
  getVideoDetail: (videoId: string) =>
    request<VideoItem & { detail: VideoDetail; stats?: VideoStatsView }>(`/api/videos/${videoId}/detail`),
  reviewElement: (elementId: string, action: "accept" | "reject" | "adjust", patch?: Partial<Pick<ElementInfo, "category" | "name" | "description" | "formula">>) =>
    request<{ id: string; status: string }>(`/api/elements/${elementId}/review`, { method: "PATCH", body: JSON.stringify({ action, patch }) }),
  listElements: (params?: { status?: string; category?: string; q?: string }) => {
    const sp = new URLSearchParams();
    if (params?.status && params.status !== "all") sp.set("status", params.status);
    if (params?.category && params.category !== "all") sp.set("category", params.category);
    if (params?.q) sp.set("q", params.q);
    const qs = sp.toString();
    return request<ElementListResp>(`/api/elements${qs ? `?${qs}` : ""}`);
  },
  /** 选题结构体检：商业五分型分布（流量/变现/人设/认知/案例） */
  topicsStructure: (limit = 300) =>
    request<{
      total: number;
      distribution: Record<string, number>;
      dominant: string | null;
      gaps: string[];
      needs_review: number;
      items: Array<{
        id: string;
        name: string;
        value_type: string;
        biz_type: string;
        secondary: string | null;
        confidence: number;
        needs_review: boolean;
        reason: string;
      }>;
    }>(`/api/elements/topics/structure?limit=${limit}`),
  /** 话术爆款元素体检：八类元素覆盖率 + 前3秒弱钩子 */
  copyTags: (limit = 500) =>
    request<{
      total: number;
      coverage: Array<{ element: string; count: number; pct: number }>;
      gaps: string[];
      bare: number;
      avg_tags: number;
      sources: { copywriting: number; quote: number; hook: number };
      hooks: {
        checked: number;
        weak: number;
        items: Array<{ id: string; name: string; position: string; elements: string[] }>;
      };
      items: Array<{
        id: string;
        name: string;
        elements: string[];
        hits: Record<string, string[]>;
        count: number;
      }>;
    }>(`/api/elements/copy/tags?limit=${limit}`),
  // ---- 语义检索（向量）----
  semanticSearch: (params: { q: string; table?: string; top_k?: number }) => {
    const sp = new URLSearchParams();
    sp.set("q", params.q);
    if (params.table && params.table !== "all") sp.set("table", params.table);
    sp.set("top_k", String(params.top_k ?? 20));
    return request<{
      query: string;
      count: number;
      items: Array<{
        table: string;
        table_alias: string;
        id: string;
        score: number;
        name: string;
        snippet: string;
        sub_type: string | null;
      }>;
    }>(`/api/elements/semantic-search?${sp.toString()}`);
  },
  getElementVersions: (elementId: string) =>
    request<{ element_id: string; element_name: string; items: ElementVersionEntry[] }>(`/api/elements/${elementId}/versions`),
  // ---- 产品库 ----
  listProducts: (params?: { industry?: string; category?: string; q?: string }) => {
    const sp = new URLSearchParams();
    if (params?.industry && params.industry !== "all") sp.set("industry", params.industry);
    if (params?.category && params.category !== "all") sp.set("category", params.category);
    if (params?.q) sp.set("q", params.q);
    const qs = sp.toString();
    return request<{ items: ProductInfo[]; industries: string[] }>(`/api/products${qs ? `?${qs}` : ""}`);
  },
  createProduct: (payload: { industry: string; category_tags: string[]; brand: string; name: string; series?: string | null; headline: string; price_range?: string | null; specs?: Array<{ k: string; v: string }>; selling_points?: Array<{ title: string; detail: string }> }) =>
    request<ProductInfo>("/api/products", { method: "POST", body: JSON.stringify(payload) }),
  autofillProduct: (payload: { industry: string; brand: string; name: string; series?: string | null; price_range?: string | null }) =>
    request<ProductAutofill>(`/api/products/autofill`, { method: "POST", body: JSON.stringify(payload) }),
  listPlatforms: () => request<PlatformStatus[]>("/api/platforms"),
  savePlatformCookies: (platform: string, cookiesText: string) =>
    request<PlatformStatus>(`/api/platforms/${platform}/cookies`, { method: "POST", body: JSON.stringify({ cookies_text: cookiesText }) }),
  detectPlatform: (platform: string) => request<PlatformStatus & { hint?: string }>(`/api/platforms/${platform}/detect`, { method: "POST" }),
  clearPlatformCookies: (platform: string) =>
    request<{ ok: boolean } & PlatformStatus>(`/api/platforms/${platform}/cookies`, { method: "DELETE" }),
  platformLoginUrl: (platform: string) => request<{ platform: string; login_url: string; label: string }>(`/api/platforms/${platform}/login-url`),
  escalateQrLogin: (sessionId: string) =>
    request<{ ok: boolean; message: string }>(`/api/collection/qr-login/escalate/${sessionId}`, {
      method: "POST",
    }),
  startQrLogin: (platform: string, headed = true, accountId?: string, label?: string) =>
    request<QrLoginState>(
      `/api/collection/qr-login/start/${platform}${qs({ headed: headed ? "true" : "", account_id: accountId, label })}`,
      { method: "POST" },
    ),
  getQrLoginStatus: (sessionId: string) =>
    request<QrLoginState>(`/api/collection/qr-login/status/${sessionId}`),
  listAccounts: (platform: string) =>
    request<{
      platform: string;
      strategy: "rotate" | "manual";
      active: string | null;
      accounts: {
        id: string;
        label: string;
        name?: string | null;
        has_avatar?: boolean;
        has_cookie: boolean;
        created_at: string | null;
        last_used_at: string | null;
      }[];
    }>(`/api/platforms/${platform}/accounts`),
  refreshAccountProfile: (platform: string, accountId: string) =>
    request<{ ok: boolean; name: string | null; has_avatar: boolean; note?: string }>(
      `/api/platforms/${platform}/accounts/${accountId}/refresh-profile`,
      { method: "POST" },
    ),
  /** 头像要带 token 取，所以拿 blob 转 objectURL；失败返回 null。 */
  fetchAccountAvatar: async (platform: string, accountId: string): Promise<string | null> => {
    try {
      const resp = await fetch(
        `${BASE}/api/platforms/${platform}/accounts/${accountId}/avatar`,
        { credentials: "include", headers: authHeader() },
      );
      if (!resp.ok) return null;
      return URL.createObjectURL(await resp.blob());
    } catch {
      return null;
    }
  },
  createAccount: (platform: string, label?: string) =>
    request<{ ok: boolean; account_id: string }>(`/api/platforms/${platform}/accounts`, {
      method: "POST",
      body: JSON.stringify({ label }),
    }),
  activateAccount: (platform: string, accountId: string) =>
    request<{ ok: boolean }>(`/api/platforms/${platform}/accounts/${accountId}/activate`, { method: "POST" }),
  deleteAccount: (platform: string, accountId: string) =>
    request<{ ok: boolean }>(`/api/platforms/${platform}/accounts/${accountId}`, { method: "DELETE" }),
  setAccountStrategy: (platform: string, strategy: "rotate" | "manual") =>
    request<{ ok: boolean }>(`/api/platforms/${platform}/strategy`, {
      method: "POST",
      body: JSON.stringify({ strategy }),
    }),
  startManualLogin: (platform: string, accountId?: string, label?: string) =>
    request<{ ok: boolean; session_id: string; platform: string; message: string; profile: string }>(
      `/api/collection/login-headed/start/${platform}${qs({ account_id: accountId, label })}`,
      { method: "POST" },
    ),
  getManualLoginStatus: (sessionId: string) =>
    request<{ status: string; logged_in: boolean; saved: boolean; closed: boolean; message: string }>(
      `/api/collection/login-headed/status/${sessionId}`,
    ),
  saveManualLogin: (sessionId: string) =>
    request<{ ok: boolean; message: string }>(`/api/collection/login-headed/save/${sessionId}`, { method: "POST" }),
  closeManualLogin: (sessionId: string) =>
    request<{ ok: boolean; message: string }>(`/api/collection/login-headed/close/${sessionId}`, { method: "POST" }),
  manualSearch: (keyword: string, limit: number = 10) => request<{ ok: boolean; keyword: string; added: { bilibili: number; douyin: number }; total: number; message: string }>("/api/collection/search", {
    method: "POST",
    body: JSON.stringify({ keyword, limit }),
  }),
  creationsChat: (messages: Array<{ role: "user" | "assistant"; content: string }>, elementIds: string[], productIds: string[] = [], platform?: string, intent?: string) =>
    request<{ reply: string; model?: string; used_elements: UsedElementRef[]; used_products?: UsedProductRef[] }>("/api/creations/chat", {
      method: "POST",
      body: JSON.stringify({ messages, element_ids: elementIds, product_ids: productIds, platform, intent }),
    }),
  guidePreview: (payload: { messages: Array<{ role: "user" | "assistant"; content: string }>; element_ids: string[]; product_ids?: string[]; platform?: string; intent?: string }) =>
    request<GuidePreviewResult>("/api/creations/guide/preview", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  guideGenerate: (payload: { messages: Array<{ role: "user" | "assistant"; content: string }>; element_ids: string[]; product_ids?: string[]; platform?: string; intent?: string; title: string; preview: GuideChapter[] }) =>
    request<CreationDetail>("/api/creations/guide/generate", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  saveCreation: (payload: { title: string; content: string; element_ids: string[]; platform?: string | null; intent?: string | null }) =>
    request<CreationItem & { assets: number }>("/api/creations", { method: "POST", body: JSON.stringify(payload) }),
  creationsContinueChat: (creationId: string, messages: Array<{ role: "user" | "assistant"; content: string }>, elementIds: string[], productIds: string[] = [], baseAssetId?: string | null) =>
    request<{ reply: string; model?: string; current_version: number; base_asset_id: string | null; used_elements: UsedElementRef[]; used_products?: UsedProductRef[] }>(
      `/api/creations/${creationId}/chat`,
      { method: "POST", body: JSON.stringify({ messages, element_ids: elementIds, product_ids: productIds, base_asset_id: baseAssetId ?? null }) }
    ),
  saveCreationVersion: (creationId: string, payload: { content: string; title?: string; element_ids: string[]; parent_asset_id?: string | null }) =>
    request<{ creation_id: string; title: string; asset: CreationAssetView }>(`/api/creations/${creationId}/versions`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  listCreations: () => request<{ creations: CreationItem[] }>("/api/creations"),
  getCreation: (creationId: string) => request<CreationDetail>(`/api/creations/${creationId}`),
  removeCreation: (creationId: string) => request<{ ok: boolean }>(`/api/creations/${creationId}`, { method: "DELETE" }),
  listCreationPublishes: (creationId: string) =>
    request<{ creation_id: string; items: CreationPublishItem[] }>(`/api/creations/${creationId}/publishes`),
  registerCreationPublish: (creationId: string, payload: { publish_platform: string; publish_url?: string | null; published_at?: string | null; stats?: Record<string, unknown> | null }) =>
    request<CreationPublishItem>(`/api/creations/${creationId}/publishes`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  removeCreationPublish: (creationId: string, publishId: string) =>
    request<{ ok: boolean }>(`/api/creations/${creationId}/publishes/${publishId}`, { method: "DELETE" }),
  mixElements: (mode: "mix" | "vary", elementIds: string[], instruction?: string) =>
    request<{ items: ElementItem[] }>("/api/elements/mix", {
      method: "POST",
      body: JSON.stringify({ mode, element_ids: elementIds, instruction: instruction || null }),
    }),
  aiUsageSummary: () => request<AiUsageSummary>("/api/ai/usage/summary"),
  aiUsageRecent: (limit = 30) => request<{ items: AiUsageRecentItem[] }>(`/api/ai/usage/recent?limit=${limit}`),
  // ---- AI 服务商 / api-key / 余额 ----
  aiProviders: () => request<ProviderListResp>("/api/ai/providers"),
  aiProviderCreate: (payload: Partial<AiProviderCard> & { key: string; name: string; base_url: string }) =>
    request<AiProviderCard>("/api/ai/providers", { method: "POST", body: JSON.stringify(payload) }),
  aiProviderUpdate: (key: string, payload: Partial<AiProviderCard> & { key: string; name: string; base_url: string }) =>
    request<AiProviderCard>(`/api/ai/providers/${key}`, { method: "PUT", body: JSON.stringify(payload) }),
  aiProviderRemove: (key: string) => request<{ ok: boolean }>(`/api/ai/providers/${key}`, { method: "DELETE" }),
  aiProviderRefreshBalance: (key: string) =>
    request<{ ok: boolean; manual: boolean; balance_cny: number | null; checked_at?: string; status?: string; note?: string }>(
      `/api/ai/providers/${key}/refresh-balance`,
      { method: "POST" }
    ),
  aiProviderSetManualBalance: (key: string, balanceCny: number | null) =>
    request<AiProviderCard>(`/api/ai/providers/${key}/balance-manual`, {
      method: "POST",
      body: JSON.stringify({ balance_cny: balanceCny }),
    }),
  aiProviderUsage: (key: string) => request<ProviderUsageDetail>(`/api/ai/providers/${key}/usage`),
  refreshVideoStats: (videoId: string) => request<VideoStatsView>(`/api/videos/${videoId}/stats-refresh`, { method: "POST" }),
  getVideoStatsHistory: (videoId: string) => request<VideoStatsHistoryView>(`/api/videos/${videoId}/stats-history`),
  // ---- 提示词模板管理 ----
  listPrompts: () => request<{ items: PromptCodeSummary[] }>("/api/prompts"),
  getPromptDetail: (code: string) => request<PromptDetail>(`/api/prompts/${code}`),
  savePromptVersion: (code: string, payload: { content: string; name?: string; activate?: boolean }) =>
    request<{ id: string; code: string; version: number; status: string; name: string }>(
      `/api/prompts/${code}/versions`,
      { method: "POST", body: JSON.stringify(payload) }
    ),
  activatePromptVersion: (code: string, version: number) =>
    request<{ code: string; version: number; status: string }>(`/api/prompts/${code}/activate`, {
      method: "POST",
      body: JSON.stringify({ version }),
    }),
  // ---- 点数计费 ----
  billingAccount: () => request<BillingAccountResp>("/api/billing/account"),
  billingRecharge: (packageKey: string) =>
    request<BillingAccountResp>("/api/billing/recharge", { method: "POST", body: JSON.stringify({ package: packageKey }) }),
  billingFreeClaim: () =>
    request<BillingAccountResp>("/api/billing/free-claim", { method: "POST" }),

  // ---- 自动采集 ----
  getCollectionConfig: () => request<any>("/api/collection/config"),
  updateCollectionConfig: (payload: any) =>
    request<any>("/api/collection/config", { method: "PUT", body: JSON.stringify(payload) }),
  getHotlistByDate: (date: string) => request<any>(`/api/collection/hotlist/${date}`),
  getHotlistDates: () => request<any>("/api/collection/hotlist/dates"),
  refreshHotlist: () => request<any>("/api/collection/hotlist/refresh", { method: "POST" }),
};
