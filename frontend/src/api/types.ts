export interface ClientRecord {
  id: string;
  display_name: string;
  contact_person: string;
  business_email: string;
  phone: string;
  content_niche: string;
  preferred_language: string;
  description: string;
  notes: string;
  default_brand_id: string | null;
  default_brand_version: number | null;
  default_export_profile_id: string | null;
  preferred_captions: Record<string, unknown>;
  status: "active" | "archived";
  project_count?: number;
  delivery_count?: number;
  created_at: string;
  updated_at: string;
  notes_history?: Array<{ id: string; note_type: string; content: string; created_at: string }>;
  brand_assignments?: Array<{ id: string; brand_id: string; brand_version: number; is_default: boolean; notes: string; created_at: string }>;
  projects?: ProjectRecord[];
  deliveries?: DeliveryPackage[];
}

export interface ProjectRecord {
  id: string;
  client_id: string;
  client_name?: string;
  name: string;
  description: string;
  content_type: string;
  preferred_language: string;
  target_platforms: string[];
  requested_clip_count: number;
  target_min_duration_sec: number;
  target_max_duration_sec: number;
  required_aspect_ratio: "9:16" | "4:5" | "1:1";
  brand_profile_id: string | null;
  brand_profile_version: number | null;
  export_profile_id: string | null;
  brand_warning?: boolean;
  caption_prefs: Record<string, unknown>;
  content_brief: string;
  style_notes: string;
  deadline_at: string | null;
  status: string;
  quoted_fee: number | null;
  agreed_fee: number | null;
  currency: string;
  payment_status: string;
  delivery_notes: string;
  media_count?: number;
  clip_count?: number;
  approved_count?: number;
  created_at: string;
  updated_at: string;
  media?: Array<{
    id: string;
    original_filename: string;
    duration_sec: number | null;
    width: number | null;
    height: number | null;
    file_size_bytes: number;
    video_codec: string;
    role: string;
    attached_at: string;
  }>;
  clip_counts?: Record<string, number>;
  work_items?: ClipWorkItemSummary[];
  deliveries?: DeliveryPackage[];
  review_events?: ReviewEvent[];
}

export interface ReviewEvent {
  id: number;
  entity_type: string;
  entity_id: string;
  previous_status: string | null;
  next_status: string;
  event_type: string;
  actor: string;
  revision_id?: string | null;
  notes: string;
  created_at: string;
}

export interface MediaAsset {
  id: string;
  original_filename: string;
  managed_rel_path: string;
  file_size_bytes: number;
  sha256: string;
  container_format: string;
  duration_sec: number | null;
  width: number | null;
  height: number | null;
  frame_rate_raw: string;
  is_vfr_suspected: boolean;
  video_codec: string;
  pixel_format: string;
  video_stream_count: number;
  audio_stream_count: number;
  probe_status: string;
  created_at: string;
}

export interface BrandProfileItem {
  id: string;
  brand_id: string;
  version: number;
  display_name: string;
  creator_handle: string;
  is_example: boolean;
  sha256: string;
  profile: Record<string, unknown>;
  created_at: string;
}

export interface ExportProfileItem {
  id: string;
  profile_id: string;
  version: number;
  display_name: string;
  target_platform: string;
  width: number;
  height: number;
  fps: number;
  profile: Record<string, unknown>;
  created_at: string;
}

export interface EnrichedCandidate {
  id: string;
  media_asset_id: string;
  media_filename: string;
  detection_run_id: string;
  transcript_id: string | null;
  rule_pack_id: string;
  work_item_id: string | null;
  work_item_status: string;
  project_id: string | null;
  project_name: string | null;
  client_name: string | null;
  anchor_sec: number;
  start_sec: number;
  end_sec: number;
  requested_start_sec: number;
  requested_end_sec: number;
  category: string;
  title: string;
  description: string;
  editorial_score: number;
  score_tier: string;
  evidence_confidence: number;
  evidence_coverage: number;
  review_required: boolean;
  supporting_evidence_ids: string[];
  created_at: string;
}

export interface EvidenceItem {
  id: string;
  evidence_type: string;
  source_modality: string;
  layer: string;
  start_sec: number;
  end_sec: number;
  raw_measurement: Record<string, unknown>;
  normalized_value: number | null;
  detection_method: string;
  rule_id: string;
  quality_state: string;
}

export interface ClipWorkItemSummary {
  id: string;
  project_id: string | null;
  project_name?: string | null;
  client_id: string | null;
  client_name?: string | null;
  media_asset_id: string;
  media_filename: string;
  candidate_id: string | null;
  title: string;
  status: string;
  active_revision_id: string | null;
  qa_status?: string | null;
  revision_approved?: number | boolean | null;
  revision_number?: number | null;
  resolved_start_sec: number;
  resolved_end_sec: number;
  updated_at: string;
}

export interface NormalizedRect {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface EditDraft {
  id: string;
  work_item_id: string;
  start_sec: number;
  end_sec: number;
  requested_start_sec: number;
  requested_end_sec: number;
  snap_review_required: boolean;
  layout_mode: string;
  manual_crop: NormalizedRect | null;
  facecam_roi: NormalizedRect | null;
  gameplay_roi: NormalizedRect | null;
  split_ratio: number;
  brand_id: string | null;
  brand_version: number | null;
  export_profile_id: string | null;
  words_per_group: number;
  profanity_masking: boolean;
  caption_font_size: number | null;
  caption_highlight_color: string | null;
  caption_primary_color: string | null;
  fade_in_sec: number;
  fade_out_sec: number;
  enable_captions: boolean;
  enable_face_tracking: boolean;
  edl_version?: string;
  edl?: EditDecisionList;
  draft_version: number;
  updated_at: string;
}

export interface ZoomKeyframe {
  timestamp_sec: number;
  zoom_factor: number;
  focus_x_norm: number;
  focus_y_norm: number;
  easing: "linear" | "ease_in" | "ease_out" | "ease_in_out";
  source: "manual" | "auto_suggestion";
}

export interface MotionOverlayElement {
  id: string;
  element_type:
    | "lower_third"
    | "speaker_card"
    | "topic_label"
    | "callout"
    | "watermark"
    | "section_indicator"
    | "shape_line"
    | "progress_bar"
    | "background_panel"
    | "annotation";
  text: string;
  subtitle: string;
  start_sec: number;
  end_sec: number | null;
  position:
    | "top_left"
    | "top_center"
    | "top_right"
    | "center"
    | "bottom_left"
    | "bottom_center"
    | "bottom_right"
    | "custom";
  x_norm: number;
  y_norm: number;
  w_norm: number;
  h_norm: number;
  color_hex: string | null;
  accent_color_hex: string | null;
  bg_color_hex: string | null;
  opacity: number;
  font_size: number | null;
  animation_in: "none" | "fade" | "slide_left" | "slide_right" | "slide_up" | "slide_down" | "scale";
  animation_out: "none" | "fade" | "slide_left" | "slide_right" | "slide_up" | "slide_down" | "scale";
  anim_duration_sec: number;
  easing: "linear" | "ease_in" | "ease_out" | "ease_in_out";
  enabled: boolean;
  from_brand_kit: boolean;
}

export interface EditDecisionList {
  edl_version: "1.0";
  template_id: string;
  source_media_id: string | null;
  source_sha256: string | null;
  clip_start_sec: number;
  clip_end_sec: number | null;
  timeline_offset_sec: number;
  framing: {
    layout_mode: string;
    split_ratio: number;
    blur_sigma: number;
    blur_dim_brightness: number;
    border_px: number;
    manual_crop: NormalizedRect | null;
    facecam_roi: NormalizedRect | null;
    gameplay_roi: NormalizedRect | null;
    exclusion_regions: NormalizedRect[];
    enable_face_tracking: boolean;
    selection_strategy: "largest_face" | "center_weighted" | "manual_track" | "keep_full_scene";
    manual_track_label: string | null;
    manual_track_index: number | null;
    multi_face_split: boolean;
    auto_zoom_enabled: boolean;
    max_zoom_factor: number;
    prevent_excessive_upscale: boolean;
    crop_keyframes: Array<{ timestamp_sec: number; crop: NormalizedRect; easing: string }>;
    zoom_keyframes: ZoomKeyframe[];
  };
  captions: {
    enabled: boolean;
    style_preset: string;
    animation_preset: "none" | "subtle_fade" | "pop_active" | "highlight_box" | "karaoke_sweep";
    density_preset: "minimal" | "balanced" | "punchy";
    words_per_group: number | null;
    font_size: number | null;
    font_weight: "regular" | "bold" | null;
    latin_font: string | null;
    devanagari_font: string | null;
    primary_color: string | null;
    highlight_color: string | null;
    outline_color: string | null;
    box_color: string | null;
    box_enabled: boolean | null;
    box_opacity: number | null;
    outline_width: number | null;
    shadow_depth: number | null;
    position_y_margin_px: number | null;
    max_chars_per_line: number;
    max_lines: number;
    emphasis_keywords: string[];
    speaker_styles: Record<string, { primary_color: string | null; highlight_color: string | null; label_prefix: string }>;
    preserve_punctuation: boolean;
    allow_emoji: boolean;
    profanity_masking: boolean | null;
  };
  motion_overlays: MotionOverlayElement[];
  transitions: {
    intro_transition: "hard_cut" | "fade_black" | "blur_in" | "zoom_in";
    intro_duration_sec: number;
    outro_transition: "hard_cut" | "fade_black" | "blur_out" | "zoom_out";
    outro_duration_sec: number;
    emphasis_freezes: Array<{ at_sec: number; duration_sec: number }>;
  };
  audio: {
    normalize_loudness: boolean;
    target_lufs: number | null;
    true_peak_dbtp: number | null;
    gain_db: number;
    voice_emphasis: boolean;
    silence_mode: "preserve" | "gentle_gate";
    fade_in_sec: number;
    fade_out_sec: number;
    ambience_rel_path: string | null;
    ambience_volume: number;
  };
  branding: {
    brand_id: string | null;
    brand_version: number | null;
    apply_colors: boolean;
    apply_fonts: boolean;
    apply_watermark: boolean;
    watermark_top_pad_px: number;
  };
  export_profile_id: string | null;
  notes: string;
}

export interface ContentStyleTemplate {
  template_id: string;
  display_name: string;
  content_type: string;
  description: string;
  default_layout: string;
  blur_dim_brightness: number;
  caption_style_preset: string;
  caption_animation_preset: string;
  caption_density_preset: string;
  words_per_group: number;
  font_size: number;
  highlight_color: string;
  box_enabled: boolean;
  default_audio_profile: string;
  default_export_profile: string;
  default_show_progress_bar: boolean;
  recommended_auto_zoom: boolean;
  notes: string;
}

export interface CaptionStylePresetSpec {
  preset_id: string;
  display_name: string;
  description: string;
  words_per_group: number;
  font_size: number;
  bold: boolean;
  box_enabled: boolean;
  animation_preset: string;
  density_preset: string;
  highlight_color_hex: string;
}

export interface AnonymousFaceTrack {
  track_index: number;
  track_label: string;
  entry_sec: number;
  exit_sec: number;
  visibility_ratio: number;
  detection_count: number;
  avg_confidence: number;
  mean_area_norm: number;
  center_distance_norm: number;
}

export interface RenderQACheckItem {
  id: string;
  status: "PASS" | "WARNING" | "REVIEW_REQUIRED" | "FAILED";
  detail: string;
}

export interface RenderQAReportPayload {
  render_revision_id: string;
  overall_status: string;
  technical_checks: RenderQACheckItem[];
  visual_checks: RenderQACheckItem[];
  summary: string;
}

export interface CaptionOverride {
  id: string;
  transcript_word_id: string;
  original_text: string;
  override_text: string;
  hidden: boolean;
  updated_at: string;
}

export interface CropKeyframe {
  id?: string;
  timestamp_sec: number;
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface RenderRevisionSummary {
  id: string;
  render_spec_id: string;
  revision_number: number;
  job_id?: string | null;
  status: string;
  approved: boolean;
  is_preview: boolean;
  encoder_used: string;
  fallback_used?: boolean;
  output_size_bytes: number;
  measured_lufs: number | null;
  measured_true_peak: number | null;
  processing_duration_sec?: number;
  qa_status: string | null;
  qa_summary: string | null;
  brand_profile_id?: string;
  brand_profile_version?: number;
  export_profile_id?: string;
  layout_mode?: string;
  work_item_id?: string | null;
  clip_title?: string | null;
  has_output?: boolean;
  has_contact_sheet?: boolean;
  contact_sheet_rel_path?: string | null;
  output_rel_path?: string | null;
  error_code?: string | null;
  error_message?: string | null;
  created_at: string;
  completed_at?: string | null;
}

export interface TranscriptWord {
  id: string;
  segment_id: string;
  word_index: number;
  text: string;
  start_sec: number | null;
  end_sec: number | null;
  probability: number | null;
  timing_status: string;
}

export interface EditorStatePayload {
  work_item: ClipWorkItemSummary & {
    media_duration_sec: number | null;
    media_width: number | null;
    media_height: number | null;
    transcript_id: string | null;
    detection_run_id: string | null;
    active_render_spec_id: string | null;
    requested_start_sec: number;
    requested_end_sec: number;
    snap_review_required: boolean;
    rejection_reason: string;
    editorial_notes: string;
    draft: EditDraft | null;
    caption_overrides: CaptionOverride[];
    crop_keyframes: CropKeyframe[];
    review_events: ReviewEvent[];
    revisions: RenderRevisionSummary[];
  };
  transcript_words: TranscriptWord[];
  transcript_segments: Array<{ id: string; start_sec: number; end_sec: number; text: string }>;
  brands: BrandProfileItem[];
  export_profiles: ExportProfileItem[];
  templates?: ContentStyleTemplate[];
  caption_presets?: CaptionStylePresetSpec[];
  face_tracks?: AnonymousFaceTrack[];
  edl?: EditDecisionList | null;
  max_snap_sec: number;
}

export interface JobRecord {
  id: string;
  media_asset_id: string | null;
  job_type: string;
  status: string;
  progress: number;
  created_at: string;
  updated_at: string;
  retry_count: number;
  max_retry_count: number;
  error_code: string | null;
  error_message: string | null;
  metadata: Record<string, unknown>;
}

export interface DeliveryPackage {
  id: string;
  client_id: string;
  project_id: string;
  package_number: number;
  label: string;
  rel_dir: string;
  zip_rel_path: string | null;
  manifest_sha256: string;
  item_count: number;
  status: string;
  notes: string;
  created_at: string;
  delivered_at: string | null;
  items: Array<{
    id: string;
    work_item_id: string;
    render_revision_id: string;
    clip_filename: string;
    output_sha256: string;
    file_size_bytes: number;
    brand_id: string;
    brand_version: number;
    export_profile_id: string;
    export_profile_version: number;
    qa_status: string;
  }>;
}

export interface OverviewPayload {
  counts: {
    active_clients: number;
    active_projects: number;
    media_assets: number;
    candidates_awaiting_review: number;
    clips_editing: number;
    renders_in_progress: number;
    clips_awaiting_approval: number;
    approved_awaiting_delivery: number;
    completed_deliveries: number;
    failed_jobs: number;
  };
  due_within_7_days: number;
  upcoming_deadlines: Array<{
    id: string;
    name: string;
    status: string;
    deadline_at: string;
    client_name: string;
    requested_clip_count: number;
    approved_count: number;
  }>;
  recent_deliveries: Array<{
    id: string;
    label: string;
    item_count: number;
    status: string;
    created_at: string;
    project_name: string;
    client_name: string;
  }>;
  active_and_failed_jobs: Array<{
    id: string;
    job_type: string;
    status: string;
    progress: number;
    error_code: string | null;
    error_message: string | null;
    updated_at: string;
  }>;
  recent_activity: ReviewEvent[];
}

export interface BusinessReportPayload {
  active_clients: number;
  active_projects: number;
  clips_produced: number;
  clips_approved: number;
  clips_delivered: number;
  outstanding_deliverables: number;
  avg_render_turnaround_sec: number | null;
  avg_revision_count: number | null;
  fee_totals_by_currency: Record<string, { quoted: number; agreed: number; paid: number }>;
  projects: Array<{
    project_id: string;
    project_name: string;
    client_id: string;
    client_name: string;
    status: string;
    deadline_at: string | null;
    overdue: boolean;
    requested_clip_count: number;
    total_clips: number;
    approved_clips: number;
    delivered_clips: number;
    outstanding_clips: number;
    quoted_fee: number | null;
    agreed_fee: number | null;
    currency: string;
    payment_status: string;
  }>;
  disclaimer: string;
}

export interface DoctorCheck {
  id: string;
  name: string;
  status: "OK" | "WARNING" | "FAILED" | "NOT CONFIGURED";
  required: boolean;
  summary: string;
  remediation: string;
}

export interface DoctorReport {
  app_version: string;
  checked_at: string;
  overall_status: string;
  exit_code: number;
  ok_count: number;
  warning_count: number;
  failed_count: number;
  not_configured_count: number;
  checks: DoctorCheck[];
}

export interface RenderQAReport {
  id: string;
  render_revision_id: string;
  overall_status: "PASS" | "WARNING" | "REVIEW_REQUIRED" | "FAILED";
  technical_checks: Array<{ name: string; status: string; detail: string }>;
  visual_checks: Array<{ name: string; status: string; detail: string }>;
  summary: string;
  created_at: string;
}

export interface PipelineStageRun {
  id: string;
  media_asset_id: string | null;
  stage_name: string;
  attempt_number: number;
  status: string;
  fingerprint: string;
  artifact_refs: Record<string, unknown>;
  progress: number;
  duration_sec: number;
  error_code: string | null;
  error_message: string | null;
  started_at: string;
  completed_at: string | null;
}

export interface PipelineRun {
  id: string;
  project_id: string | null;
  client_id: string | null;
  media_asset_id: string | null;
  pipeline_version: string;
  policy_id: string | null;
  config_fingerprint: string;
  status: string;
  current_stage: string | null;
  waiting_reason: string | null;
  waiting_payload: {
    message?: string;
    tracks?: Array<{
      stream_index: number;
      codec: string;
      channels: number;
      language?: string | null;
      title?: string | null;
    }>;
    work_item_ids?: string[];
    render_revision_ids?: string[];
    qa_report_ids?: string[];
  };
  progress: number;
  selected_audio_stream_index: number | null;
  audio_selection_reason: string | null;
  transcription_id: string | null;
  detection_run_id: string | null;
  candidate_ids: string[];
  work_item_ids: string[];
  render_revision_ids: string[];
  qa_report_ids: string[];
  delivery_package_id: string | null;
  error_code: string | null;
  error_message: string | null;
  recovery_meta: Record<string, unknown>;
  is_batch: boolean;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
  updated_at: string;
  stages?: PipelineStageRun[];
  checkpoints?: Array<{ stage_name: string; media_asset_id: string | null; fingerprint: string; verified: boolean; created_at: string }>;
  errors?: Array<{ id: number; stage_name: string; error_code: string; error_message: string; recoverable: boolean; created_at: string }>;
  batch_items?: Array<{ id: string; media_asset_id: string; original_filename: string; status: string; current_stage: string | null; candidate_count: number; error_code: string | null; error_message: string | null }>;
}

export interface ProjectProcessingSummary {
  project_id: string;
  source_duration_sec: number;
  candidates_detected: number;
  candidates_shortlisted: number;
  candidates_rendered: number;
  candidates_approved: number;
  candidates_rejected: number;
  qa_warnings: number;
  total_processing_sec: number;
  total_render_sec: number;
  delivered_clip_count: number;
  updated_at: string;
}

export interface SourceInspectionPayload {
  source_type: string;
  source_identifier: string;
  original_ref_redacted: string;
  title: string;
  availability_state: string;
  expected_format: string;
  expected_size_bytes: number | null;
  supports_range: boolean;
  acquirable: boolean;
  explanation: string;
  alternatives: string[];
  metadata: Record<string, unknown>;
}

export interface AcquisitionSegment {
  id: string;
  sequence_number: number;
  filename: string;
  status: string;
  duration_sec: number;
  size_bytes: number;
  sha256: string | null;
  probe_status: string;
  video_codec: string;
  audio_codec: string;
  gap_before_sec: number;
  overlap_before_sec: number;
  discontinuity: boolean;
  warning_message: string;
  capture_utc_start: string | null;
  finalized_at: string | null;
}

export interface AcquisitionSession {
  id: string;
  source_id: string;
  client_id: string | null;
  project_id: string | null;
  source_type: string;
  source_ref_redacted: string;
  capture_topology: string;
  status: string;
  segment_duration_sec: number;
  container_format: string;
  total_segments: number;
  total_bytes: number;
  total_duration_sec: number;
  reconnect_count: number;
  interruption_count: number;
  timeline_gap_count: number;
  overlap_count: number;
  media_asset_id: string | null;
  error_code: string | null;
  error_message: string | null;
  recovery: Record<string, unknown>;
  started_at: string | null;
  ended_at: string | null;
  created_at: string;
  updated_at: string;
  segments?: AcquisitionSegment[];
  events?: Array<{ id: number; event_type: string; message: string; created_at: string }>;
  live_status?: ObsLiveStatus;
}

export interface ObsLiveStatus {
  obs_connection_state: string;
  record_active: boolean;
  record_paused: boolean;
  record_duration_ms: number;
  record_bytes: number;
  stream_active: boolean;
  control_mode: string;
  recording_dir: string;
  last_checked_at: string;
}

export interface ObsScanItem {
  filename: string;
  size_bytes: number;
  modified_at: string;
  age_sec: number;
  classification: "finalized_candidate" | "active_or_unsettled" | "already_imported" | "invalid";
  reason: string;
  probe_status: string;
  probe_warning: string;
  duration_sec: number | null;
  video_codec: string;
  audio_codec: string;
  audio_stream_count: number;
}

export interface ObsScanResult {
  ok: boolean;
  error?: string;
  recording_dir: string;
  items: ObsScanItem[];
  finalized_count: number;
  active_or_unsettled_count: number;
  already_imported_count: number;
  total_finalized_bytes: number;
  compatible_for_concat: boolean;
  compatibility_note: string;
}

export interface ObsTestConnectionResult {
  ok: boolean;
  error_code?: string;
  message?: string;
  host?: string;
  port?: number;
  control_mode?: string;
  capabilities?: {
    obs_version: string;
    obs_websocket_version: string;
    rpc_version: number;
    supports_split_record_file: boolean;
    platform: string;
  };
  record_status?: {
    output_active: boolean;
    output_paused: boolean;
    output_duration_ms: number;
    output_bytes: number;
  };
  stream_status?: {
    output_active: boolean;
    output_duration_ms: number;
  };
}

export interface ObsProfile {
  id: string;
  name: string;
  host: string;
  port: number;
  topology: "same_pc" | "two_pc_lan";
  allow_remote_lan: boolean;
  control_enabled: boolean;
  recording_dir: string;
  auto_split_hint_sec: number;
  srt_enabled: boolean;
  srt_listen_host: string;
  srt_port: number;
  last_version: string;
  last_rpc_version: number | null;
  capabilities: Record<string, unknown>;
}

export interface AcquisitionDiagnosticsPayload {
  disk: {
    volume: string;
    free_gb: number | null;
    total_gb: number | null;
    warn_gb: number;
    emergency_reserve_gb: number;
  };
  segment_defaults: {
    segment_duration_sec: number;
    container_format: string;
  };
  operational?: {
    active_sessions: number;
    recovery_required_sessions: number;
    partial_sessions: number;
    reconnects_total: number;
    timeline_gaps_total: number;
    failed_segments: number;
    last_successful_segment_at: string | null;
  };
  adapters: Array<{
    adapter_id: string;
    source_type: string;
    available: boolean;
    status: string;
    summary: string;
    capabilities: Record<string, unknown>;
    limitations: string[];
  }>;
}

export interface EvalProfile {
  id: string;
  content_type: string;
  display_name: string;
  criteria: string[];
  notes: string;
  version: number;
}

export interface EvalOverviewPayload {
  dataset_count: number;
  active_gold_annotations: number;
  candidate_reviews_count: number;
  unreviewed_candidates_count: number;
  benchmark_run_count: number;
  real_media_member_count: number;
  benchmarks_by_content_type: Record<string, number>;
  warnings: string[];
  event_categories: string[];
  rejection_reasons: string[];
  rubric_dimensions: Record<string, string[]>;
  profiles: EvalProfile[];
}

export interface EvalDatasetSummary {
  id: string;
  dataset_key: string;
  version: number;
  name: string;
  description: string;
  content_type: string;
  niche: string;
  primary_language: string;
  script_profile: string;
  status: string;
  is_synthetic: boolean;
  reviewer_name: string;
  frozen_at: string | null;
  media_count?: number;
  active_annotation_count?: number;
  review_count?: number;
  benchmark_count?: number;
  created_at: string;
  updated_at: string;
}

export interface EvalGoldAnnotation {
  id: string;
  media_asset_id: string;
  annotation_version: number;
  start_sec: number;
  end_sec: number;
  event_category: string;
  event_description: string;
  context_before: string;
  context_after: string;
  value_reason: string;
  opening_hook: string;
  reaction_required: boolean;
  importance_label: string;
  reviewer_name: string;
  reviewer_confidence: number | null;
  notes: string;
  is_active: boolean;
  created_at: string;
}

export interface EvalDatasetDetail extends EvalDatasetSummary {
  media: Array<{ media_asset_id: string; original_filename: string; source_sha256: string; duration_sec: number | null; authorization_basis: string }>;
  annotations: EvalGoldAnnotation[];
  reviews: Array<{ id: string; candidate_id: string; decision: string; blind_mode: boolean; initial_human_decision: string | null; rejection_reason: string; created_at: string }>;
  transcript_corrections: Array<{ id: string; transcription_id: string; original_text: string; corrected_text: string; created_at: string }>;
  benchmark_runs: Array<{ id: string; dataset_version: number; content_type: string; app_version: string; ruleset_version: string; is_synthetic: boolean; execution_sec: number; created_at: string }>;
}

export interface EvalBenchmarkRun {
  id: string;
  dataset_id: string;
  dataset_version: number;
  content_type: string;
  app_version: string;
  ruleset_version: string;
  scoring_version: string;
  transcription_model_revision: string;
  is_synthetic: boolean;
  execution_sec: number;
  metrics: Record<string, unknown>;
  created_at: string;
}

export interface ModelAuditRecord {
  id: string;
  model_name: string;
  local_digest: string;
  family: string;
  purpose: string;
  quantization: string;
  size_bytes: number;
  installed_locally: boolean;
  repo_url: string;
  license_spdx: string;
  license_source_url: string;
  commercial_use_status: string;
  redistribution_status: string;
  verification_status: string;
  notes: string;
  verified_at: string;
}

export interface VisionHealthPayload {
  reachable: boolean;
  base_url: string;
  ollama_version: string;
  installed_count: number;
  vision_models: string[];
  embedding_models: string[];
  loaded_models: Array<{ name: string; size_vram: number }>;
  vram_used_mb: number | null;
  ram_used_mb: number | null;
  enabled_in_config: boolean;
  default_model: string;
  comparison_model: string;
  embedding_model: string;
  active_capture_session: boolean;
}

export interface VisionModelInfo {
  model_name: string;
  digest: string;
  size_bytes: number;
  family: string;
  parameter_size: string;
  quantization: string;
  context_length: number | null;
  embedding_length: number | null;
  capabilities: string[];
  license_spdx: string;
  verification_status: string;
  commercial_use_status: string;
}

export interface VisualSampledFrame {
  id: string;
  frame_index: number;
  timestamp_sec: number;
  sampling_reason: string;
  width: number;
  height: number;
  size_bytes: number;
  sha256: string;
  scene_delta: number;
  cleaned_up: boolean;
}

export interface VisualEvidenceClaim {
  id: string;
  task_type: string;
  epistemic_layer: string;
  claim_text: string;
  supporting_frame_ids: string[];
  timestamps_sec: number[];
  confidence_category: string;
  explanation: string;
  limitations: string;
  verified_refs: boolean;
}

export interface VisualAnalysisRun {
  id: string;
  candidate_id: string;
  content_type: string;
  prompt_version: string;
  model_name: string;
  model_digest: string;
  quantization: string;
  ollama_version: string;
  status: string;
  verification_status: string;
  recommendation: string;
  visual_confidence: string;
  recommendation_reason: string;
  scene_type: string;
  reaction_visible: boolean | null;
  context_needed: string;
  parse_valid: boolean;
  schema_valid: boolean;
  inference_duration_sec: number;
  load_duration_sec: number;
  prompt_eval_count: number | null;
  eval_count: number | null;
  peak_vram_mb: number | null;
  peak_ram_used_mb: number | null;
  error_code: string | null;
  error_message: string | null;
  is_synthetic: boolean;
  frames: VisualSampledFrame[];
  claims: VisualEvidenceClaim[];
  created_at: string;
}

export interface ModelComparisonSummary {
  id: string;
  comparison_kind: string;
  candidate_id: string;
  content_type: string;
  prompt_version: string;
  input_fingerprint: string;
  model_a_name: string;
  model_b_name: string;
  status: string;
  is_synthetic: boolean;
  identical_inputs_verified: boolean;
  metrics: {
    frame_count?: number;
    agreement_on_verification?: boolean;
    agreement_on_recommendation?: boolean;
    human_review_decision?: string | null;
    winner_declared?: string | null;
    winner_note?: string;
    model_a?: Record<string, unknown>;
    model_b?: Record<string, unknown>;
  };
  model_a_run?: VisualAnalysisRun | null;
  model_b_run?: VisualAnalysisRun | null;
  created_at: string;
}

export interface PublishingOAuthConfig {
  configured: boolean;
  client_id_env: string;
  client_secret_env: string;
  redirect_uri: string;
  cipher_scheme: string;
}

export interface PublishingOverviewPayload {
  counts: {
    total_uploads: number;
    published_videos: number;
    scheduled_videos: number;
    pending_uploads: number;
    failed_uploads: number;
    connected_channels: number;
  };
  oauth_config: PublishingOAuthConfig;
  categories: Array<{ id: string; label: string }>;
  quota: {
    daily_limit_units: number;
    estimated_upload_cost_units: number;
    note: string;
  };
  defaults: {
    privacy: "private" | "unlisted" | "public";
    chunk_size_bytes: number;
    max_concurrent_uploads: number;
    scheduler_poll_sec: number;
    max_retries: number;
  };
  privacy_options: Array<"private" | "unlisted" | "public">;
}

export interface PublishingConnection {
  id: string;
  provider: string;
  client_id: string | null;
  connection_label: string;
  account_hint: string;
  granted_scopes: string[];
  cipher_scheme: string;
  access_token_expires_at: string | null;
  has_refresh_token: boolean;
  status: string;
  last_error_code: string | null;
  last_error_message: string | null;
  last_checked_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface PublishingChannel {
  id: string;
  connection_id: string;
  provider: string;
  client_id: string | null;
  external_channel_id: string;
  official_title: string;
  local_alias: string;
  handle: string;
  thumbnail_url: string;
  subscriber_count: number | null;
  video_count: number | null;
  view_count: number | null;
  is_default: boolean;
  status: string;
  allow_cross_client: boolean;
  permissions: Record<string, unknown>;
  connection_status: string;
  connection_label: string;
  account_hint: string;
  granted_scopes: string[];
  last_checked_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface YouTubeMetadataPayload {
  title: string;
  description: string;
  tags: string[];
  category_id: string;
  default_language: string;
  default_audio_language?: string | null;
  made_for_kids: boolean;
  playlist_id?: string | null;
  recording_date?: string | null;
  append_hashtags?: boolean;
  caption_language?: string | null;
  caption_name?: string | null;
}

export interface PublishingMetadataTemplate {
  id: string;
  client_id: string | null;
  name: string;
  provider: string;
  title_template: string;
  description_template: string;
  category_id: string;
  default_language: string;
  tags: string[];
  default_privacy: "private" | "unlisted" | "public";
  made_for_kids: boolean;
  default_playlist_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface PrePublishValidationReport {
  ready: boolean;
  checks: Array<{ id: string; status: "PASS" | "WARNING" | "BLOCKED"; detail: string }>;
  resolved_rel_path: string;
  file_size_bytes: number;
  file_sha256: string;
  summary: string;
}

export interface PublishingJob {
  id: string;
  idempotency_key: string;
  provider: string;
  client_id: string | null;
  project_id: string | null;
  media_asset_id: string;
  work_item_id: string | null;
  render_revision_id: string | null;
  delivery_package_id: string | null;
  channel_id: string;
  channel_name: string;
  external_channel_id: string;
  source_file_rel_path: string;
  source_file_sha256: string;
  thumbnail_rel_path: string | null;
  caption_rel_path: string | null;
  status: string;
  privacy_status: "private" | "unlisted" | "public";
  public_publish_confirmed: boolean;
  scheduled_publish_at: string | null;
  local_timezone: string;
  metadata: YouTubeMetadataPayload;
  validation_report: Partial<PrePublishValidationReport>;
  external_video_id: string | null;
  external_video_url: string | null;
  progress: number;
  bytes_uploaded: number;
  total_bytes: number;
  upload_speed_bps: number | null;
  eta_sec: number | null;
  retry_count: number;
  max_retry_count: number;
  error_code: string | null;
  error_message: string | null;
  recommended_action: string;
  upload_session_status: string | null;
  upload_next_offset: number | null;
  upload_chunk_size: number | null;
  created_at: string;
  updated_at: string;
  published_at: string | null;
}

export interface PublishingEvent {
  id: number;
  entity_type: string;
  entity_id: string;
  event_type: string;
  previous_state: string | null;
  next_state: string | null;
  actor: string;
  message: string;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface PublishingPolicy {
  id: string;
  project_id: string;
  client_id: string | null;
  enabled: boolean;
  auto_queue_approved: boolean;
  auto_suggest_metadata: boolean;
  default_channel_id: string | null;
  default_template_id: string | null;
  default_privacy: "private" | "unlisted" | "public";
  allow_scheduled_auto: boolean;
  require_public_confirmation: boolean;
  updated_at: string;
}

export interface InstagramMediaDeliveryDiagnostics {
  mode: string;
  configured: boolean;
  status: string;
  detail: string;
  max_staged_bytes?: number;
  exposes_local_filesystem?: boolean;
  binds_public_interface?: boolean;
}

export interface InstagramOverviewPayload {
  counts: {
    connected_accounts: number;
    pending_reels: number;
    processing_containers: number;
    ready_to_publish: number;
    published_reels: number;
    failed_jobs: number;
  };
  oauth_config: {
    configured: boolean;
    app_id_env: string;
    app_secret_env: string;
    redirect_uri_env: string;
    redirect_uri: string;
    graph_api_version: string;
    auth_mode: string;
    cipher_scheme: string;
    scopes: string[];
    media_delivery: InstagramMediaDeliveryDiagnostics;
    capabilities: Record<string, unknown>;
  };
  specs: {
    spec_version: string;
    containers: string[];
    video_codecs: string[];
    audio_codec: string;
    audio_sample_rate_recommended_hz: number;
    fps_range: [number, number];
    duration_min_sec: number;
    duration_warn_sec: number;
    duration_max_sec: number;
    warn_file_size_bytes: number;
    max_file_size_bytes: number;
    caption_max_chars: number;
    max_hashtags: number;
    share_to_feed_default: boolean;
  };
  policy: string;
}

export interface InstagramAccountRecord extends PublishingChannel {
  auth_mode: string;
  account_type: string;
  token_expires_at: string | null;
  capabilities: Record<string, unknown>;
}

export interface InstagramReelJob extends Omit<PublishingJob, "metadata"> {
  account_type: string;
  channel_handle: string;
  container_id: string | null;
  container_status_code: string | null;
  container_status_detail: string;
  media_delivery_id: string | null;
  container_share_to_feed: boolean | null;
  container_poll_count: number;
  container_permalink: string | null;
  metadata: {
    caption?: string;
    hashtags?: string[];
    share_to_feed?: boolean;
    cover_url?: string | null;
    title?: string;
    description?: string;
    tags?: string[];
    category_id?: string;
    default_language?: string;
    made_for_kids?: boolean;
  };
}

export interface TemporaryMediaDeliveryRecord {
  id: string;
  publishing_job_id: string | null;
  media_asset_id: string;
  provider: string;
  delivery_mode: string;
  file_sha256: string;
  file_size_bytes: number;
  mime_type: string;
  public_url_redacted: string;
  status: string;
  expires_at: string;
  access_count: number;
  last_error: string | null;
  created_at: string;
  cleaned_at: string | null;
}
