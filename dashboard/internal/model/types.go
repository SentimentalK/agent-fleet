// Package model holds the schema-v1 wire types shared by the fleet-board
// server and its tests. It contains no I/O so validation stays deterministic.
package model

import (
	"fmt"
	"net/url"
	"regexp"
	"sort"
	"strings"
	"time"
)

// SchemaVersion is the only accepted payload version.
const SchemaVersion = 1

// Statuses are the snake_case Orca item states.
var Statuses = []string{"needs_you", "in_progress", "waiting", "planned", "done", "canceled"}

var statusSet = func() map[string]bool {
	m := make(map[string]bool, len(Statuses))
	for _, s := range Statuses {
		m[s] = true
	}
	return m
}()

var (
	hostIDRe = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,31}$`)
	weekRe   = regexp.MustCompile(`^\d{4}-W(?:0[1-9]|[1-4]\d|5[0-3])$`)
)

// ValidHostID reports whether id is a safe storage key.
func ValidHostID(id string) bool { return hostIDRe.MatchString(id) }

// ValidWeek reports whether week matches YYYY-Www with an ISO week 01..53.
func ValidWeek(week string) bool { return weekRe.MatchString(week) }

// ValidHTTPURL accepts only absolute http(s) URLs. Empty strings are invalid;
// callers decide whether empty is allowed.
func ValidHTTPURL(raw string) bool {
	u, err := url.Parse(raw)
	if err != nil {
		return false
	}
	if u.Scheme != "http" && u.Scheme != "https" {
		return false
	}
	return u.Host != ""
}

// Counts is the per-status rollup used by hosts and the merged board.
type Counts struct {
	NeedsYou   int `json:"needs_you"`
	InProgress int `json:"in_progress"`
	Waiting    int `json:"waiting"`
	Planned    int `json:"planned"`
	Done       int `json:"done"`
	Canceled   int `json:"canceled"`
	Total      int `json:"total"`
}

// Add increments the bucket for status and the total.
func (c *Counts) Add(status string) {
	c.Total++
	switch status {
	case "needs_you":
		c.NeedsYou++
	case "in_progress":
		c.InProgress++
	case "waiting":
		c.Waiting++
	case "planned":
		c.Planned++
	case "done":
		c.Done++
	case "canceled":
		c.Canceled++
	}
}

// RecomputeCounts derives counts from items, never trusting publisher totals.
func RecomputeCounts(items []Item) Counts {
	var c Counts
	for _, it := range items {
		c.Add(it.Status)
	}
	return c
}

// LiveWorker is one process-verified active worker joined to a card.
type LiveWorker struct {
	DispatchID string  `json:"dispatch_id"`
	Agent      string  `json:"agent"`
	Host       string  `json:"host"`
	StartedAt  *string `json:"started_at"`
}

// LiveActivity summarizes the worker state attached to a single item.
type LiveActivity struct {
	IsWorking     bool         `json:"is_working"`
	ActiveCount   int          `json:"active_count"`
	ActiveWorkers []LiveWorker `json:"active_workers"`
	LatestSummary *string      `json:"latest_summary"`
}

// Link is a normalized reference (dispatch, PR, URL, ...) on an item.
type Link struct {
	Kind          string  `json:"kind"`
	Ref           string  `json:"ref"`
	Title         string  `json:"title"`
	URL           *string `json:"url"`
	State         string  `json:"state"`
	IsLive        bool    `json:"is_live"`
	Agent         string  `json:"agent"`
	Host          string  `json:"host"`
	StartedAt     *string `json:"started_at"`
	SettledAt     *string `json:"settled_at"`
	ReportSubject *string `json:"report_subject"`
	ReportBody    *string `json:"report_body"`
}

// Comment is a redacted recent item comment.
type Comment struct {
	Author    string  `json:"author"`
	Body      string  `json:"body"`
	CreatedAt *string `json:"created_at"`
}

// Item is one Orca item as published by its owning host.
type Item struct {
	UID            string       `json:"uid"`
	Number         int          `json:"number"`
	Title          string       `json:"title"`
	Description    string       `json:"description"`
	DoneMeans      string       `json:"done_means"`
	Status         string       `json:"status"`
	Projects       []string     `json:"projects"`
	Question       *string      `json:"question"`
	WaitNote       *string      `json:"wait_note"`
	CloseNote      *string      `json:"close_note"`
	LiveActivity   LiveActivity `json:"live_activity"`
	Links          []Link       `json:"links"`
	RecentComments []Comment    `json:"recent_comments"`
	Version        int          `json:"version"`
	CreatedAt      *string      `json:"created_at"`
	UpdatedAt      *string      `json:"updated_at"`
	LastActivityAt *string      `json:"last_activity_at"`
	ClosedAt       *string      `json:"closed_at"`

	// Optional additive hints populated by sync_board.py v2. Zero values remain
	// valid for older schema-v1 publishers.
	CommentCount      int  `json:"comment_count,omitempty"`
	ImageCount        int  `json:"image_count,omitempty"`
	HasDeliveryReport bool `json:"has_delivery_report,omitempty"`
}

// ---------------------------------------------------------------------------
// Item detail (schema v1) — per-ticket timeline, delivery report and media.
// ---------------------------------------------------------------------------

// MediaRef is one screenshot attachment. Local filesystem paths are never part
// of this wire type.
type MediaRef struct {
	SHA256    string `json:"sha256"`
	Name      string `json:"name"`
	MIME      string `json:"mime,omitempty"`
	Bytes     int64  `json:"bytes"`
	Available bool   `json:"available"`
	Note      string `json:"note,omitempty"`
}

// AskQuestion is one approval prompt with its selectable options.
type AskQuestion struct {
	Prompt      string   `json:"prompt"`
	Options     []string `json:"options"`
	Recommended *int     `json:"recommended,omitempty"`
}

// AskBlock is the approval request payload attached to a commented event.
type AskBlock struct {
	Context   string        `json:"context,omitempty"`
	Questions []AskQuestion `json:"questions"`
}

// ItemEvent is one normalized entry in a ticket's activity timeline.
type ItemEvent struct {
	ID         string     `json:"id"`
	Kind       string     `json:"kind"`
	ActorKind  string     `json:"actor_kind"`
	ActorLabel string     `json:"actor_label"`
	At         *string    `json:"at"`
	Text       string     `json:"text,omitempty"`
	StatusFrom string     `json:"status_from,omitempty"`
	StatusTo   string     `json:"status_to,omitempty"`
	Cause      string     `json:"cause,omitempty"`
	Links      []string   `json:"links,omitempty"`
	Images     []MediaRef `json:"images,omitempty"`
	Ask        *AskBlock  `json:"ask,omitempty"`
	AnswersID  string     `json:"answers_id,omitempty"`
	Skipped    []string   `json:"skipped,omitempty"`
}

// DeliveryReport is the deterministically pinned plain-language report.
type DeliveryReport struct {
	Source      string     `json:"source"`
	EventID     string     `json:"event_id,omitempty"`
	AuthorLabel string     `json:"author_label"`
	At          *string    `json:"at"`
	Body        string     `json:"body"`
	Images      []MediaRef `json:"images,omitempty"`
}

// Reference is one clickable external link extracted from a ticket.
type Reference struct {
	Kind  string `json:"kind"`
	Label string `json:"label"`
	URL   string `json:"url"`
}

// ItemDetail is the rich per-ticket payload stored at
// details/<host_id>/<number>.json.
type ItemDetail struct {
	SchemaVersion  int             `json:"schema_version"`
	HostID         string          `json:"host_id"`
	UID            string          `json:"uid"`
	Number         int             `json:"number"`
	Version        int             `json:"version"`
	FetchedAtUTC   string          `json:"fetched_at_utc"`
	DeliveryReport *DeliveryReport `json:"delivery_report"`
	References     []Reference     `json:"references"`
	Media          []MediaRef      `json:"media"`
	Events         []ItemEvent     `json:"events"`
}

// ItemDetailResponse merges live board state with stored detail.
type ItemDetailResponse struct {
	SchemaVersion   int         `json:"schema_version"`
	GeneratedAtUTC  string      `json:"generated_at_utc"`
	DetailAvailable bool        `json:"detail_available"`
	Item            BoardItem   `json:"item"`
	Detail          *ItemDetail `json:"detail"`
}

// HostSnapshot is the per-host payload stored at hosts/<host_id>.json.
type HostSnapshot struct {
	SchemaVersion       int    `json:"schema_version"`
	HostID              string `json:"host_id"`
	HostLabel           string `json:"host_label"`
	BotName             string `json:"bot_name"`
	SyncedAtUTC         string `json:"synced_at_utc"`
	SyncIntervalSeconds int    `json:"sync_interval_seconds"`
	WorkerProbeOK       bool   `json:"worker_probe_ok"`
	ActiveWorkersTotal  int    `json:"active_workers_total"`
	Counts              Counts `json:"counts"`
	Items               []Item `json:"items"`
}

// HostStatus is one host row in GET /api/board.
type HostStatus struct {
	HostID              string `json:"host_id"`
	HostLabel           string `json:"host_label"`
	BotName             string `json:"bot_name"`
	SyncedAtUTC         string `json:"synced_at_utc"`
	SyncIntervalSeconds int    `json:"sync_interval_seconds"`
	AgeSeconds          int    `json:"age_seconds"`
	OnlineState         string `json:"online_state"`
	ActiveWorkersTotal  int    `json:"active_workers_total"`
	Counts              Counts `json:"counts"`
}

// BoardItem is an Item plus host-derived routing fields.
type BoardItem struct {
	CardKey                string `json:"card_key"`
	HostID                 string `json:"host_id"`
	HostLabel              string `json:"host_label"`
	HostOnlineState        string `json:"host_online_state"`
	HostSyncedAtUTC        string `json:"host_synced_at_utc"`
	EffectiveActivityState string `json:"effective_activity_state"`
	Item
}

// Board is the merged read response.
type Board struct {
	SchemaVersion           int          `json:"schema_version"`
	GeneratedAtUTC          string       `json:"generated_at_utc"`
	OfflineThresholdSeconds int          `json:"offline_threshold_seconds"`
	Hosts                   []HostStatus `json:"hosts"`
	Counts                  Counts       `json:"counts"`
	Projects                []string     `json:"projects"`
	Items                   []BoardItem  `json:"items"`
}

// StackRole describes one active subscription role in the radar.
type StackRole struct {
	Plan        string   `json:"plan"`
	Models      []string `json:"models"`
	MonthlyUSD  float64  `json:"monthly_usd"`
	MonthlyCAD  float64  `json:"monthly_cad"`
	BillingNote string   `json:"billing_note"`
}

// LocalStack describes local-hardware capability and upgrade target.
type LocalStack struct {
	HardwareProfile string  `json:"hardware_profile"`
	UpgradeTarget   string  `json:"upgrade_target"`
	ActiveModel     *string `json:"active_model"`
}

// ActiveStack is the current brain/hands/local stack and totals.
type ActiveStack struct {
	Brain           StackRole  `json:"brain"`
	Hands           StackRole  `json:"hands"`
	Local           LocalStack `json:"local"`
	TotalMonthlyUSD float64    `json:"total_monthly_usd"`
	TotalMonthlyCAD float64    `json:"total_monthly_cad"`
}

// Decision is the weekly recommendation card.
type Decision struct {
	Action            string   `json:"action"`
	BadgeLabel        string   `json:"badge_label"`
	Headline          string   `json:"headline"`
	Rationale         []string `json:"rationale"`
	MonthlyDeltaUSD   float64  `json:"monthly_delta_usd"`
	MonthlyDeltaCAD   float64  `json:"monthly_delta_cad"`
	PolicyDiffSummary *string  `json:"policy_diff_summary"`
	Confidence        string   `json:"confidence"`
	VerifiedByBrain   bool     `json:"verified_by_brain"`
}

// Pricing is the model cost block. Nulls mean "not applicable".
type Pricing struct {
	BillingType            string   `json:"billing_type"`
	InputUSDPer1M          *float64 `json:"input_usd_per_1m"`
	OutputUSDPer1M         *float64 `json:"output_usd_per_1m"`
	CachedInputUSDPer1M    *float64 `json:"cached_input_usd_per_1m"`
	SubscriptionUSDMonthly *float64 `json:"subscription_usd_monthly"`
	EstimatedMonthlyCAD    *float64 `json:"estimated_monthly_cad"`
	PricingVerifiedAt      string   `json:"pricing_verified_at"`
	SourceURL              *string  `json:"source_url"`
}

// Capabilities is the benchmark/speed block.
type Capabilities struct {
	ContextK      *float64 `json:"context_k"`
	CodingScore   *float64 `json:"coding_score"`
	BenchmarkName string   `json:"benchmark_name"`
	SpeedTokPerS  *float64 `json:"speed_tok_per_s"`
}

// LocalFit describes whether a local model fits current/upgrade hardware.
type LocalFit struct {
	MinVRAMGB          float64 `json:"min_vram_gb"`
	Quantization       string  `json:"quantization"`
	FitsCurrent6GBVRAM bool    `json:"fits_current_6gb_vram"`
	FitsMacMini24GB    bool    `json:"fits_mac_mini_24gb"`
	FitsMacMini64GB    bool    `json:"fits_mac_mini_64gb"`
	Verdict            string  `json:"verdict"`
}

// RadarModel is one row of the weekly comparison table.
type RadarModel struct {
	ID            string       `json:"id"`
	Name          string       `json:"name"`
	Provider      string       `json:"provider"`
	Tier          string       `json:"tier"`
	Status        string       `json:"status"`
	PrivacyScope  string       `json:"privacy_scope"`
	Pricing       Pricing      `json:"pricing"`
	Capabilities  Capabilities `json:"capabilities"`
	LocalFit      *LocalFit    `json:"local_fit"`
	ReleaseDate   string       `json:"release_date"`
	IsNewThisWeek bool         `json:"is_new_this_week"`
	Notes         string       `json:"notes"`
}

// NotableChange is a dated market change.
type NotableChange struct {
	Date      string  `json:"date"`
	Tier      string  `json:"tier"`
	Summary   string  `json:"summary"`
	SourceURL *string `json:"source_url"`
}

// Source is a checked pricing/benchmark source.
type Source struct {
	Name      string `json:"name"`
	URL       string `json:"url"`
	CheckedAt string `json:"checked_at"`
}

// Radar is the weekly model market snapshot stored at radar/<week>.json.
type Radar struct {
	SchemaVersion  int             `json:"schema_version"`
	Week           string          `json:"week"`
	GeneratedAt    string          `json:"generated_at"`
	FXRateUSDToCAD float64         `json:"fx_rate_usd_to_cad"`
	FXSource       string          `json:"fx_source"`
	FXDate         string          `json:"fx_date"`
	ActiveStack    ActiveStack     `json:"active_stack"`
	Decision       Decision        `json:"decision"`
	Models         []RadarModel    `json:"models"`
	NotableChanges []NotableChange `json:"notable_changes"`
	Sources        []Source        `json:"sources"`
}

// RadarWeekSummary is one entry of GET /api/radar/weeks.
type RadarWeekSummary struct {
	Week            string  `json:"week"`
	GeneratedAt     string  `json:"generated_at"`
	Action          string  `json:"action"`
	Headline        string  `json:"headline"`
	TotalMonthlyCAD float64 `json:"total_monthly_cad"`
	MonthlyDeltaCAD float64 `json:"monthly_delta_cad"`
}

var (
	tierSet     = map[string]bool{"frontier_brain": true, "budget_hands": true, "local": true}
	modelStatus = map[string]bool{"active": true, "candidate": true, "watch": true, "avoid": true}
	privacySet  = map[string]bool{"all_repos": true, "public_only": true, "local_offline": true}
	billingSet  = map[string]bool{"subscription": true, "api_payg": true, "local_hardware": true}
	actionSet   = map[string]bool{"keep": true, "ab_test": true, "switch": true}
	confSet     = map[string]bool{"high": true, "medium": true, "low": true}
)

func checkTime(label, value string) error {
	if _, err := time.Parse(time.RFC3339, value); err != nil {
		return fmt.Errorf("%s must be RFC3339: %w", label, err)
	}
	return nil
}

func checkOptionalTime(label string, value *string) error {
	if value == nil {
		return nil
	}
	return checkTime(label, *value)
}

func checkURL(label string, value *string) error {
	if value == nil || *value == "" {
		return nil
	}
	if !ValidHTTPURL(*value) {
		return fmt.Errorf("%s must be an absolute http(s) URL", label)
	}
	return nil
}

// NormalizeSnapshot canonicalizes URLs, projects, and slice shapes in place.
// Invalid URLs become null instead of being rendered as links.
func NormalizeSnapshot(s *HostSnapshot) {
	if s.Items == nil {
		s.Items = []Item{}
	}
	for i := range s.Items {
		it := &s.Items[i]
		if it.Projects == nil {
			it.Projects = []string{}
		}
		it.Projects = normalizeProjects(it.Projects)
		if it.Links == nil {
			it.Links = []Link{}
		}
		for j := range it.Links {
			u := it.Links[j].URL
			if u != nil && (*u == "" || !ValidHTTPURL(*u)) {
				it.Links[j].URL = nil
			}
		}
		if it.RecentComments == nil {
			it.RecentComments = []Comment{}
		}
		if it.LiveActivity.ActiveWorkers == nil {
			it.LiveActivity.ActiveWorkers = []LiveWorker{}
		}
	}
	s.Counts = RecomputeCounts(s.Items)
}

func normalizeProjects(in []string) []string {
	seen := make(map[string]bool, len(in))
	out := make([]string, 0, len(in))
	for _, p := range in {
		p = strings.ToLower(strings.TrimSpace(p))
		if p == "" || seen[p] {
			continue
		}
		seen[p] = true
		out = append(out, p)
	}
	sort.Strings(out)
	return out
}

// ValidateSnapshot enforces the schema-v1 host payload contract.
func ValidateSnapshot(s *HostSnapshot) error {
	if s.SchemaVersion != SchemaVersion {
		return fmt.Errorf("schema_version must be %d", SchemaVersion)
	}
	if !ValidHostID(s.HostID) {
		return fmt.Errorf("host_id must match ^[a-z0-9][a-z0-9_-]{0,31}$")
	}
	if strings.TrimSpace(s.HostLabel) == "" || len(s.HostLabel) > 64 {
		return fmt.Errorf("host_label must be 1..64 characters")
	}
	if len(s.BotName) > 128 {
		return fmt.Errorf("bot_name is too long")
	}
	if err := checkTime("synced_at_utc", s.SyncedAtUTC); err != nil {
		return err
	}
	if s.SyncIntervalSeconds < 0 || s.SyncIntervalSeconds > 86400 {
		return fmt.Errorf("sync_interval_seconds is out of range")
	}
	if s.ActiveWorkersTotal < 0 {
		return fmt.Errorf("active_workers_total must be >= 0")
	}
	if len(s.Items) > 5000 {
		return fmt.Errorf("too many items")
	}
	for i, it := range s.Items {
		prefix := fmt.Sprintf("items[%d]", i)
		if strings.TrimSpace(it.UID) == "" || len(it.UID) > 128 {
			return fmt.Errorf("%s.uid must be 1..128 characters", prefix)
		}
		if it.Number < 0 {
			return fmt.Errorf("%s.number must be >= 0", prefix)
		}
		if strings.TrimSpace(it.Title) == "" || len(it.Title) > 500 {
			return fmt.Errorf("%s.title must be 1..500 characters", prefix)
		}
		if len(it.Description) > 20000 || len(it.DoneMeans) > 5000 {
			return fmt.Errorf("%s text is too long", prefix)
		}
		if !statusSet[it.Status] {
			return fmt.Errorf("%s.status %q is not a schema-v1 status", prefix, it.Status)
		}
		if len(it.Projects) > 20 {
			return fmt.Errorf("%s has too many projects", prefix)
		}
		for _, p := range it.Projects {
			if len(p) > 64 {
				return fmt.Errorf("%s project name is too long", prefix)
			}
		}
		if it.Version < 0 {
			return fmt.Errorf("%s.version must be >= 0", prefix)
		}
		if it.CommentCount < 0 || it.ImageCount < 0 {
			return fmt.Errorf("%s comment/image hints must be >= 0", prefix)
		}
		if err := checkOptionalTime(prefix+".created_at", it.CreatedAt); err != nil {
			return err
		}
		if err := checkOptionalTime(prefix+".updated_at", it.UpdatedAt); err != nil {
			return err
		}
		if err := checkOptionalTime(prefix+".last_activity_at", it.LastActivityAt); err != nil {
			return err
		}
		if err := checkOptionalTime(prefix+".closed_at", it.ClosedAt); err != nil {
			return err
		}
		if len(it.Links) > 200 {
			return fmt.Errorf("%s has too many links", prefix)
		}
		if it.LiveActivity.ActiveCount < 0 || len(it.LiveActivity.ActiveWorkers) > 200 {
			return fmt.Errorf("%s.live_activity is out of range", prefix)
		}
		for j := range it.Links {
			l := it.Links[j]
			lp := fmt.Sprintf("%s.links[%d]", prefix, j)
			if len(l.Kind) > 32 || len(l.Ref) > 512 || len(l.Title) > 500 {
				return fmt.Errorf("%s has an overlong field", lp)
			}
			if err := checkURL(lp+".url", l.URL); err != nil {
				return err
			}
			if err := checkOptionalTime(lp+".started_at", l.StartedAt); err != nil {
				return err
			}
			if err := checkOptionalTime(lp+".settled_at", l.SettledAt); err != nil {
				return err
			}
		}
		for j := range it.RecentComments {
			c := it.RecentComments[j]
			if len(c.Body) > 4000 || len(c.Author) > 128 {
				return fmt.Errorf("%s.recent_comments[%d] is too long", prefix, j)
			}
			if err := checkOptionalTime(fmt.Sprintf("%s.recent_comments[%d].created_at", prefix, j), c.CreatedAt); err != nil {
				return err
			}
		}
	}
	return nil
}

// NormalizeRadar canonicalizes optional URL fields and slice shapes.
func NormalizeRadar(r *Radar) {
	r.ActiveStack.Brain.Models = nonNilStrings(r.ActiveStack.Brain.Models)
	r.ActiveStack.Hands.Models = nonNilStrings(r.ActiveStack.Hands.Models)
	r.Decision.Rationale = nonNilStrings(r.Decision.Rationale)
	if r.Models == nil {
		r.Models = []RadarModel{}
	}
	for i := range r.Models {
		u := r.Models[i].Pricing.SourceURL
		if u != nil && (*u == "" || !ValidHTTPURL(*u)) {
			r.Models[i].Pricing.SourceURL = nil
		}
	}
	if r.NotableChanges == nil {
		r.NotableChanges = []NotableChange{}
	}
	for i := range r.NotableChanges {
		u := r.NotableChanges[i].SourceURL
		if u != nil && (*u == "" || !ValidHTTPURL(*u)) {
			r.NotableChanges[i].SourceURL = nil
		}
	}
	if r.Sources == nil {
		r.Sources = []Source{}
	}
}

func nonNilStrings(in []string) []string {
	if in == nil {
		return []string{}
	}
	return in
}

func nonNegative(label string, v *float64) error {
	if v != nil && *v < 0 {
		return fmt.Errorf("%s must be >= 0", label)
	}
	return nil
}

// ValidateRadar enforces the schema-v1 weekly radar contract.
func ValidateRadar(r *Radar) error {
	if r.SchemaVersion != SchemaVersion {
		return fmt.Errorf("schema_version must be %d", SchemaVersion)
	}
	if !ValidWeek(r.Week) {
		return fmt.Errorf("week must match YYYY-Www")
	}
	if err := checkTime("generated_at", r.GeneratedAt); err != nil {
		return err
	}
	if r.FXRateUSDToCAD <= 0 {
		return fmt.Errorf("fx_rate_usd_to_cad must be > 0")
	}
	if r.FXDate != "" {
		if _, err := time.Parse("2006-01-02", r.FXDate); err != nil {
			return fmt.Errorf("fx_date must be YYYY-MM-DD")
		}
	}
	if !actionSet[r.Decision.Action] {
		return fmt.Errorf("decision.action must be keep, ab_test, or switch")
	}
	if !confSet[r.Decision.Confidence] {
		return fmt.Errorf("decision.confidence must be high, medium, or low")
	}
	if strings.TrimSpace(r.Decision.Headline) == "" || len(r.Decision.Headline) > 500 {
		return fmt.Errorf("decision.headline must be 1..500 characters")
	}
	if strings.TrimSpace(r.Decision.BadgeLabel) == "" || len(r.Decision.BadgeLabel) > 80 {
		return fmt.Errorf("decision.badge_label must be 1..80 characters")
	}
	if len(r.Decision.Rationale) > 20 {
		return fmt.Errorf("decision.rationale has too many entries")
	}
	if r.ActiveStack.TotalMonthlyUSD < 0 || r.ActiveStack.TotalMonthlyCAD < 0 {
		return fmt.Errorf("active_stack totals must be >= 0")
	}
	if r.ActiveStack.Brain.MonthlyUSD < 0 || r.ActiveStack.Brain.MonthlyCAD < 0 ||
		r.ActiveStack.Hands.MonthlyUSD < 0 || r.ActiveStack.Hands.MonthlyCAD < 0 {
		return fmt.Errorf("active_stack role totals must be >= 0")
	}
	if len(r.Models) == 0 {
		return fmt.Errorf("models must contain at least one model")
	}
	if len(r.Models) > 500 {
		return fmt.Errorf("too many models")
	}
	seen := make(map[string]bool, len(r.Models))
	for i, m := range r.Models {
		p := fmt.Sprintf("models[%d]", i)
		if strings.TrimSpace(m.ID) == "" || len(m.ID) > 160 {
			return fmt.Errorf("%s.id must be 1..160 characters", p)
		}
		if seen[m.ID] {
			return fmt.Errorf("%s.id %q is duplicated", p, m.ID)
		}
		seen[m.ID] = true
		if strings.TrimSpace(m.Name) == "" || len(m.Name) > 160 {
			return fmt.Errorf("%s.name must be 1..160 characters", p)
		}
		if strings.TrimSpace(m.Provider) == "" || len(m.Provider) > 80 {
			return fmt.Errorf("%s.provider must be 1..80 characters", p)
		}
		if !tierSet[m.Tier] {
			return fmt.Errorf("%s.tier must be frontier_brain, budget_hands, or local", p)
		}
		if !modelStatus[m.Status] {
			return fmt.Errorf("%s.status must be active, candidate, watch, or avoid", p)
		}
		if !privacySet[m.PrivacyScope] {
			return fmt.Errorf("%s.privacy_scope is invalid", p)
		}
		if !billingSet[m.Pricing.BillingType] {
			return fmt.Errorf("%s.pricing.billing_type is invalid", p)
		}
		for label, v := range map[string]*float64{
			"input_usd_per_1m":         m.Pricing.InputUSDPer1M,
			"output_usd_per_1m":        m.Pricing.OutputUSDPer1M,
			"cached_input_usd_per_1m":  m.Pricing.CachedInputUSDPer1M,
			"subscription_usd_monthly": m.Pricing.SubscriptionUSDMonthly,
			"estimated_monthly_cad":    m.Pricing.EstimatedMonthlyCAD,
			"context_k":                m.Capabilities.ContextK,
			"coding_score":             m.Capabilities.CodingScore,
			"speed_tok_per_s":          m.Capabilities.SpeedTokPerS,
		} {
			if err := nonNegative(p+"."+label, v); err != nil {
				return err
			}
		}
		if m.Capabilities.CodingScore != nil && *m.Capabilities.CodingScore > 100 {
			return fmt.Errorf("%s.capabilities.coding_score must be <= 100", p)
		}
		if err := checkURL(p+".pricing.source_url", m.Pricing.SourceURL); err != nil {
			return err
		}
		if m.ReleaseDate != "" {
			if _, err := time.Parse("2006-01-02", m.ReleaseDate); err != nil {
				return fmt.Errorf("%s.release_date must be YYYY-MM-DD", p)
			}
		}
		if m.LocalFit != nil && m.LocalFit.MinVRAMGB < 0 {
			return fmt.Errorf("%s.local_fit.min_vram_gb must be >= 0", p)
		}
	}
	for i, n := range r.NotableChanges {
		p := fmt.Sprintf("notable_changes[%d]", i)
		if n.Date != "" {
			if _, err := time.Parse("2006-01-02", n.Date); err != nil {
				return fmt.Errorf("%s.date must be YYYY-MM-DD", p)
			}
		}
		if n.Tier != "" && !tierSet[n.Tier] {
			return fmt.Errorf("%s.tier is invalid", p)
		}
		if strings.TrimSpace(n.Summary) == "" || len(n.Summary) > 1000 {
			return fmt.Errorf("%s.summary must be 1..1000 characters", p)
		}
		if err := checkURL(p+".source_url", n.SourceURL); err != nil {
			return err
		}
	}
	for i, s := range r.Sources {
		p := fmt.Sprintf("sources[%d]", i)
		if strings.TrimSpace(s.Name) == "" || len(s.Name) > 160 {
			return fmt.Errorf("%s.name must be 1..160 characters", p)
		}
		if !ValidHTTPURL(s.URL) {
			return fmt.Errorf("%s.url must be an absolute http(s) URL", p)
		}
		if s.CheckedAt != "" {
			if _, err := time.Parse("2006-01-02", s.CheckedAt); err != nil {
				return fmt.Errorf("%s.checked_at must be YYYY-MM-DD", p)
			}
		}
	}
	return nil
}

var (
	sha256Re = regexp.MustCompile(`^[0-9a-f]{64}$`)
	mimeSet  = map[string]bool{
		"image/png":  true,
		"image/jpeg": true,
		"image/webp": true,
		"image/gif":  true,
	}
)

// ValidSHA256 reports whether raw is a lowercase 64-character hex digest.
func ValidSHA256(raw string) bool { return sha256Re.MatchString(raw) }

func validMediaRef(label string, m MediaRef) error {
	if len(m.Name) > 120 {
		return fmt.Errorf("%s.name must be <= 120 characters", label)
	}
	if len(m.Note) > 160 {
		return fmt.Errorf("%s.note must be <= 160 characters", label)
	}
	if m.Bytes < 0 {
		return fmt.Errorf("%s.bytes must be >= 0", label)
	}
	if m.Available {
		if !ValidSHA256(m.SHA256) {
			return fmt.Errorf("%s.sha256 is invalid for an available attachment", label)
		}
		if m.MIME != "" && !mimeSet[m.MIME] {
			return fmt.Errorf("%s.mime is not an allowed image type", label)
		}
	}
	return nil
}

// NormalizeItemDetail canonicalizes slice shapes and drops unusable
// references. It never trusts client-provided URLs.
func NormalizeItemDetail(d *ItemDetail) {
	if d.References == nil {
		d.References = []Reference{}
	}
	refs := make([]Reference, 0, len(d.References))
	seen := make(map[string]bool, len(d.References))
	for _, ref := range d.References {
		if !ValidHTTPURL(ref.URL) || ref.Kind == "" {
			continue
		}
		if seen[ref.URL] {
			continue
		}
		seen[ref.URL] = true
		if ref.Label == "" {
			ref.Label = ref.URL
		}
		refs = append(refs, ref)
	}
	d.References = refs
	if d.Media == nil {
		d.Media = []MediaRef{}
	}
	if d.Events == nil {
		d.Events = []ItemEvent{}
	}
	for i := range d.Events {
		ev := &d.Events[i]
		if ev.Ask != nil {
			if ev.Ask.Questions == nil {
				ev.Ask.Questions = []AskQuestion{}
			}
			for j := range ev.Ask.Questions {
				q := &ev.Ask.Questions[j]
				if q.Options == nil {
					q.Options = []string{}
				}
				if q.Recommended != nil && (*q.Recommended < 0 || *q.Recommended >= len(q.Options)) {
					q.Recommended = nil
				}
			}
		}
		if ev.Images == nil {
			ev.Images = nil
		}
	}
	if d.DeliveryReport != nil && d.DeliveryReport.Images == nil {
		d.DeliveryReport.Images = nil
	}
}

// ValidateItemDetail enforces the schema-v1 rich-detail contract.
func ValidateItemDetail(d *ItemDetail) error {
	if d.SchemaVersion != SchemaVersion {
		return fmt.Errorf("schema_version must be %d", SchemaVersion)
	}
	if !ValidHostID(d.HostID) {
		return fmt.Errorf("host_id must match ^[a-z0-9][a-z0-9_-]{0,31}$")
	}
	if strings.TrimSpace(d.UID) == "" || len(d.UID) > 128 {
		return fmt.Errorf("uid must be 1..128 characters")
	}
	if d.Number < 1 || d.Number > 9999999999 {
		return fmt.Errorf("number must be in 1..9999999999")
	}
	if d.Version < 0 {
		return fmt.Errorf("version must be >= 0")
	}
	if err := checkTime("fetched_at_utc", d.FetchedAtUTC); err != nil {
		return err
	}
	if len(d.Events) > 500 {
		return fmt.Errorf("too many events")
	}
	if len(d.References) > 200 {
		return fmt.Errorf("too many references")
	}
	if len(d.Media) > 100 {
		return fmt.Errorf("too many media entries")
	}
	for i, m := range d.Media {
		if err := validMediaRef(fmt.Sprintf("media[%d]", i), m); err != nil {
			return err
		}
	}
	if d.DeliveryReport != nil {
		dr := d.DeliveryReport
		switch dr.Source {
		case "comment", "close_note", "dispatch_report":
		default:
			return fmt.Errorf("delivery_report.source is invalid")
		}
		if len(dr.Body) > 32000 {
			return fmt.Errorf("delivery_report.body is too long")
		}
		if len(dr.AuthorLabel) > 128 {
			return fmt.Errorf("delivery_report.author_label is too long")
		}
		if err := checkOptionalTime("delivery_report.at", dr.At); err != nil {
			return err
		}
		if len(dr.Images) > 100 {
			return fmt.Errorf("delivery_report has too many images")
		}
		for i, m := range dr.Images {
			if err := validMediaRef(fmt.Sprintf("delivery_report.images[%d]", i), m); err != nil {
				return err
			}
		}
	}
	for i, ref := range d.References {
		p := fmt.Sprintf("references[%d]", i)
		if len(ref.Kind) > 32 || len(ref.Label) > 500 {
			return fmt.Errorf("%s has an overlong field", p)
		}
		if !ValidHTTPURL(ref.URL) {
			return fmt.Errorf("%s.url must be an absolute http(s) URL", p)
		}
	}
	for i := range d.Events {
		ev := &d.Events[i]
		p := fmt.Sprintf("events[%d]", i)
		if strings.TrimSpace(ev.ID) == "" || len(ev.ID) > 64 {
			return fmt.Errorf("%s.id must be 1..64 characters", p)
		}
		if strings.TrimSpace(ev.Kind) == "" || len(ev.Kind) > 32 {
			return fmt.Errorf("%s.kind must be 1..32 characters", p)
		}
		if len(ev.ActorKind) > 16 || len(ev.ActorLabel) > 128 {
			return fmt.Errorf("%s actor fields are too long", p)
		}
		if len(ev.Text) > 32000 {
			return fmt.Errorf("%s.text is too long", p)
		}
		if len(ev.StatusFrom) > 32 || len(ev.StatusTo) > 32 || len(ev.Cause) > 64 {
			return fmt.Errorf("%s status fields are too long", p)
		}
		if err := checkOptionalTime(p+".at", ev.At); err != nil {
			return err
		}
		if len(ev.Links) > 200 {
			return fmt.Errorf("%s has too many links", p)
		}
		if len(ev.Images) > 100 {
			return fmt.Errorf("%s has too many images", p)
		}
		for j, m := range ev.Images {
			if err := validMediaRef(fmt.Sprintf("%s.images[%d]", p, j), m); err != nil {
				return err
			}
		}
		if ev.Ask != nil {
			if len(ev.Ask.Context) > 4000 || len(ev.Ask.Questions) > 20 {
				return fmt.Errorf("%s.ask is out of range", p)
			}
			for j, q := range ev.Ask.Questions {
				if len(q.Prompt) > 2000 || len(q.Options) > 20 {
					return fmt.Errorf("%s.ask.questions[%d] is out of range", p, j)
				}
				for _, opt := range q.Options {
					if len(opt) > 500 {
						return fmt.Errorf("%s.ask.questions[%d] option is too long", p, j)
					}
				}
				if q.Recommended != nil && (*q.Recommended < 0 || *q.Recommended >= len(q.Options)) {
					return fmt.Errorf("%s.ask.questions[%d].recommended is out of range", p, j)
				}
			}
		}
		if len(ev.AnswersID) > 64 || len(ev.Skipped) > 20 {
			return fmt.Errorf("%s answer fields are out of range", p)
		}
	}
	return nil
}
