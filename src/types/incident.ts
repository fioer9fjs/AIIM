export type VerificationStatus = 'alleged' | 'confirmed' | 'disputed';

export type LifecyclePhase =
  | 'design_and_training'
  | 'testing_and_validation'
  | 'deployment_and_integration'
  | 'operation_and_monitoring'
  | 'decommissioning';

export type SystemClassification =
  | 'high_risk_regulated'
  | 'general_purpose_model'
  | 'autonomous_agent'
  | 'biometric_identification'
  | 'critical_infrastructure_component'
  | 'dual_use_security'
  | 'unclassified';

export type RootCauseCategory =
  | 'data'
  | 'model'
  | 'human'
  | 'governance'
  | 'external'
  | 'undetermined';

export type HarmDomain =
  | 'persons_physical'
  | 'persons_mental'
  | 'persons_rights'
  | 'property'
  | 'environment'
  | 'systemic_integrity'
  | 'societal';

export type Temporality = 'actual' | 'potential' | 'latent';

export type Severity = 'critical' | 'high' | 'medium' | 'low';

export type SourceType =
  | 'google_news_rss'
  | 'gdelt'
  | 'tech_news_rss'
  | 'security_rss'
  | 'regulatory_rss'
  | 'vendor_status'
  | 'aiid'
  | 'arxiv'
  | 'other';

export const SOURCE_TYPE_LABELS: Record<SourceType, string> = {
  google_news_rss: 'Google News RSS',
  gdelt: 'GDELT 2.0',
  tech_news_rss: 'Tech & AI News RSS',
  security_rss: 'Security RSS',
  regulatory_rss: 'Regulatory & Enforcement',
  vendor_status: 'Vendor Status',
  aiid: 'AI Incident Database',
  arxiv: 'ArXiv AI Safety',
  other: 'Other',
};

/** Return a clean human-readable label for a SourceType value. */
export function formatSourceType(source?: SourceType | string): string {
  const key = (source || 'google_news_rss') as SourceType;
  if (Object.prototype.hasOwnProperty.call(SOURCE_TYPE_LABELS, key)) {
    return SOURCE_TYPE_LABELS[key];
  }
  return String(key).replace(/_/g, ' ');
}

// Event-Chain / Incident Evolution Phases
export type MilestonePhase =
  | 'initial_report'
  | 'technical_disclosure'
  | 'impact_escalation'
  | 'investigation'
  | 'regulatory_action'
  | 'legal_settlement'
  | 'remediation'
  | 'follow_up';

export interface IncidentMilestone {
  date: string;
  title: string;
  summary_delta: string;
  phase: MilestonePhase;
  source_url: string;
  source_type?: SourceType;
}

// Impact Scope Taxonomy: Discrete Single Event vs Macro Industry Trend
export type ImpactScope = 'discrete_incident' | 'cumulative_macro_trend';

// MIT & AIID Taxonomy Additions
export type IncidentIntent = 'intentional_misuse' | 'unintentional_failure';

export type PrimaryPurpose =
  | 'generative_content'
  | 'autonomous_mobility'
  | 'biometric_surveillance'
  | 'financial_fintech'
  | 'healthcare_medical'
  | 'recruitment_hr'
  | 'defense_national_security'
  | 'content_recommendation'
  | 'other';

export type HarmType =
  | 'discrimination_bias'
  | 'privacy_breach'
  | 'physical_safety'
  | 'misinformation'
  | 'economic_labor'
  | 'copyright_ip'
  | 'psychological_harm'
  | 'national_security';

export type EUAIActTier = 'prohibited' | 'high_risk' | 'limited_risk' | 'minimal_risk';

export type NISTAIRMFFunction = 'GOVERN' | 'MAP' | 'MEASURE' | 'MANAGE';

export type ISO42001Category =
  | 'Internal_Governance'
  | 'Data_&_Resources'
  | 'System_Impact'
  | 'Operational_Security';

export interface ConfidenceScores {
  verification_status: number;
  lifecycle_phase: number;
  system_classification: number;
  root_cause_category: number;
  harm_domain: number;
  severity: number;
}

export interface AIIncident {
  incident_id: string;
  title: string;
  summary: string;
  full_text?: string;
  date: string;
  verification_status: VerificationStatus;
  lifecycle_phase: LifecyclePhase;
  system_classification: SystemClassification;
  root_cause_category: RootCauseCategory;
  root_cause_subtype: string;
  failure_mode: string;
  harm_domain: HarmDomain;
  temporality: Temporality;
  severity: Severity;
  
  // Impact Scope: Single Event vs Macro Industry Trend
  impact_scope?: ImpactScope;

  // Alleged occurrence date when distinct from publication / first-reported date
  alleged_incident_date?: string;

  // Data Origin Telemetry
  source_type?: SourceType;
  timeline?: IncidentMilestone[];
  last_updated_date?: string;

  // Estimated Financial Damage (USD) & Valuation Methodology
  financial_damage_usd?: number;
  valuation_methodology?:
    | 'explicit_confirmed'
    | 'macro_statistic'
    | 'unquantified'
    | 'theoretical_academic'
    | 'vsl_benchmark'
    | 'statutory_formula'
    | 'regulatory_turnover'
    | 'cyber_breach_report'
    | 'empirical_estimate';

  // MIT & AIID Extensions
  intent?: IncidentIntent;
  primary_purpose?: PrimaryPurpose;
  harm_type?: HarmType;
  eu_ai_act_tier?: EUAIActTier;
  natsec_impact?: boolean;

  // Enterprise Compliance Frameworks
  nist_ai_rmf_function?: NISTAIRMFFunction;
  iso_42001_category?: ISO42001Category;

  confidence_scores: ConfidenceScores;
  geographic_scope: string[];
  affected_parties: string[];
  source_urls: string[];
  related_incidents: string[];
}

export interface GraphNode {
  id: string;
  title: string;
  severity: Severity;
  harm_domain: HarmDomain;
}

export interface GraphEdge {
  edge_id: string;
  source_id: string;
  target_id: string;
  relation_type: 'lawsuit' | 'regulatory_action' | 'patch' | 'fork' | 'related_cause';
  description: string;
  confidence: number;
}

export function formatFinancialDamage(usd?: number): string {
  if (!usd || usd <= 0) return 'N/A';
  if (usd >= 1_000_000_000) return `$${(usd / 1_000_000_000).toFixed(2)}B`;
  if (usd >= 1_000_000) return `$${(usd / 1_000_000).toFixed(2)}M`;
  if (usd >= 1_000) return `$${(usd / 1_000).toFixed(0)}K`;
  return `$${usd.toLocaleString()}`;
}

export function sanitizeExternalUrl(url: string): string {
  if (!url || typeof url !== 'string') return '#';
  const trimmed = url.trim();
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === 'https:' || parsed.protocol === 'http:') {
      return parsed.href;
    }
  } catch {
    return '#';
  }
  return '#';
}

export function escapeHtml(str: string): string {
  if (!str || typeof str !== 'string') return '';
  return str
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export function computeFinancialImpactTotals(incidents: AIIncident[]): { discreteTotalUSD: number; macroBenchmarkUSD: number } {
  let discreteTotalUSD = 0;
  let macroBenchmarkUSD = 0;

  incidents.forEach((inc) => {
    const usd = inc.financial_damage_usd || 0;
    if (usd > 0) {
      if (inc.impact_scope === 'cumulative_macro_trend' || usd >= 5_000_000_000) {
        macroBenchmarkUSD += usd;
      } else {
        discreteTotalUSD += usd;
      }
    }
  });

  return { discreteTotalUSD, macroBenchmarkUSD };
}
