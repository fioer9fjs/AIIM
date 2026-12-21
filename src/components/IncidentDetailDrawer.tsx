import React, { useEffect } from 'react';
import { X, ExternalLink, AlertTriangle, ShieldAlert, DollarSign, ChevronLeft, ChevronRight, GitCommit } from 'lucide-react';
import { AIIncident, GraphEdge, formatFinancialDamage, sanitizeExternalUrl, formatSourceType } from '../types/incident';

interface IncidentDetailDrawerProps {
  incident: AIIncident | null;
  edges: GraphEdge[];
  allIncidents: AIIncident[];
  onClose: () => void;
  onSelectRelated: (incident: AIIncident) => void;
}

export const IncidentDetailDrawer: React.FC<IncidentDetailDrawerProps> = ({
  incident,
  edges,
  allIncidents,
  onClose,
  onSelectRelated
}) => {
  useEffect(() => {
    if (!incident) return;

    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        onClose();
      }
    };

    window.addEventListener('keydown', handleKeyDown);
    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener('keydown', handleKeyDown);
    };
  }, [incident, onClose]);

  if (!incident) return null;

  const incidentMap = new Map(allIncidents.map((i) => [i.incident_id, i]));
  const currentIndex = allIncidents.findIndex((i) => i.incident_id === incident.incident_id);

  const handlePrev = () => {
    if (currentIndex > 0) {
      onSelectRelated(allIncidents[currentIndex - 1]);
    }
  };

  const handleNext = () => {
    if (currentIndex >= 0 && currentIndex < allIncidents.length - 1) {
      onSelectRelated(allIncidents[currentIndex + 1]);
    }
  };

  const connectedEdges = edges.filter(
    (e) => e.source_id === incident.incident_id || e.target_id === incident.incident_id
  );

  return (
    <div className="drawer-backdrop" onClick={onClose}>
      <div
        className="drawer-panel"
        role="dialog"
        aria-modal="true"
        aria-label={incident.title}
        onClick={(e) => e.stopPropagation()}
      >
        {/* Drawer Header with Stepper Buttons */}
        <div className="drawer-header">
          <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap', minWidth: 0 }}>
            <span style={{ fontFamily: 'monospace', fontSize: '0.85rem', color: 'var(--accent-cyan)', fontWeight: 600 }}>
              {incident.incident_id}
            </span>
            <span style={{ fontSize: '0.75rem', color: 'var(--text-muted)' }}>
              ({currentIndex + 1} of {allIncidents.length})
            </span>
          </div>

          <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', flexShrink: 0 }}>
            {/* Feed Navigation Buttons */}
            <button
              type="button"
              onClick={handlePrev}
              disabled={currentIndex <= 0}
              className="button button-outline drawer-nav-btn"
              style={{ opacity: currentIndex <= 0 ? 0.4 : 1 }}
              title="Previous Incident"
              aria-label="Previous incident"
            >
              <ChevronLeft size={16} aria-hidden="true" />
            </button>
            <button
              type="button"
              onClick={handleNext}
              disabled={currentIndex >= allIncidents.length - 1}
              className="button button-outline drawer-nav-btn"
              style={{ opacity: currentIndex >= allIncidents.length - 1 ? 0.4 : 1 }}
              title="Next Incident"
              aria-label="Next incident"
            >
              <ChevronRight size={16} aria-hidden="true" />
            </button>

            <button
              type="button"
              onClick={onClose}
              className="drawer-close-btn"
              title="Close"
              aria-label="Close incident details"
            >
              <X size={22} aria-hidden="true" />
            </button>
          </div>
        </div>

        {/* Drawer Body */}
        <div className="drawer-body">
          <div>
            <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap', marginBottom: '0.75rem' }}>
              <span className={`badge badge-${incident.severity}`}>{incident.severity}</span>
              <span className={`badge badge-${incident.verification_status}`}>{incident.verification_status}</span>
              <span className="badge" style={{ backgroundColor: 'rgba(168, 85, 247, 0.2)', color: '#d8b4fe' }}>
                Src: {formatSourceType(incident.source_type)}
              </span>
              {incident.impact_scope === 'cumulative_macro_trend' || (incident.financial_damage_usd || 0) >= 5_000_000_000 ? (
                <span className="badge" style={{ backgroundColor: 'rgba(168, 85, 247, 0.2)', color: '#c084fc', border: '1px solid rgba(168, 85, 247, 0.4)' }}>
                  🌐 Macro Industry Report
                </span>
              ) : (
                <span className="badge" style={{ backgroundColor: 'rgba(52, 211, 153, 0.15)', color: '#34d399', border: '1px solid rgba(52, 211, 153, 0.3)' }}>
                  📌 Discrete Single Event
                </span>
              )}
              {incident.financial_damage_usd ? incident.financial_damage_usd > 0 ? (
                <>
                  <span className="badge" style={{ backgroundColor: 'rgba(16, 185, 129, 0.2)', color: '#34d399', display: 'inline-flex', alignItems: 'center', gap: '0.2rem', fontWeight: 700 }}>
                    <DollarSign size={12} /> Est. Impact: {formatFinancialDamage(incident.financial_damage_usd)}
                  </span>
                  <span className="badge" style={{ backgroundColor: 'rgba(56, 189, 248, 0.15)', color: '#38bdf8', border: '1px solid rgba(56, 189, 248, 0.3)', fontSize: '0.65rem' }}>
                    {incident.valuation_methodology === 'explicit_confirmed' && '🟢 Confirmed / Reported Loss'}
                    {incident.valuation_methodology === 'macro_statistic' && '🌐 Macro Industry Report'}
                    {incident.valuation_methodology === 'vsl_benchmark' && '🟡 DOT VSL Benchmark'}
                    {incident.valuation_methodology === 'statutory_formula' && '🔵 Statutory Formula'}
                    {incident.valuation_methodology === 'cyber_breach_report' && '🟣 Cyber Breach Baseline'}
                    {incident.valuation_methodology === 'regulatory_turnover' && '🟠 Regulatory Turnover'}
                    {(!incident.valuation_methodology || incident.valuation_methodology === 'empirical_estimate') && '📉 Reported Damage'}
                  </span>
                </>
              ) : null : null}
              {incident.eu_ai_act_tier && (
                <span className="badge" style={{ backgroundColor: 'rgba(59, 130, 246, 0.2)', color: '#93c5fd' }}>
                  EU: {incident.eu_ai_act_tier.replace('_', ' ')}
                </span>
              )}
              {incident.natsec_impact && (
                <span className="badge" style={{ backgroundColor: 'rgba(239, 68, 68, 0.25)', color: '#fca5a5', display: 'inline-flex', alignItems: 'center', gap: '0.2rem' }}>
                  <ShieldAlert size={12} /> NatSec Impact
                </span>
              )}
              {incident.timeline && incident.timeline.length > 1 && (
                <span className="badge" style={{ backgroundColor: 'rgba(56, 189, 248, 0.15)', color: '#38bdf8', border: '1px solid rgba(56, 189, 248, 0.3)', display: 'inline-flex', alignItems: 'center', gap: '0.25rem' }}>
                  <GitCommit size={12} /> {incident.timeline.length} Milestones
                </span>
              )}
            </div>
            <h2 style={{ fontSize: '1.25rem', fontWeight: 700, lineHeight: 1.3 }}>{incident.title}</h2>
            <div style={{ display: 'flex', gap: '1rem', marginTop: '0.35rem', fontSize: '0.8rem', color: 'var(--text-dim)', flexWrap: 'wrap' }}>
              <span>📅 <strong>First Reported:</strong> {incident.date}</span>
              {incident.last_updated_date && incident.last_updated_date !== incident.date && (
                <span style={{ color: 'var(--accent-purple)' }}>🔄 <strong>Last Updated:</strong> {incident.last_updated_date}</span>
              )}
              {incident.alleged_incident_date && incident.alleged_incident_date !== incident.date && (
                <span style={{ color: 'var(--accent-cyan)' }}>⏱️ <strong>Alleged Occurrence:</strong> {incident.alleged_incident_date}</span>
              )}
            </div>
          </div>

          <div className="detail-section">
            <h4>Executive Summary</h4>
            <p style={{ fontSize: '0.9rem', color: 'var(--text-main)', lineHeight: 1.5 }}>{incident.summary}</p>
          </div>

          {incident.timeline && incident.timeline.length > 1 && (
            <div className="detail-section" style={{ borderColor: 'rgba(56, 189, 248, 0.3)', backgroundColor: 'rgba(15, 23, 42, 0.35)' }}>
              <h4 style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: '0.35rem', color: 'var(--accent-cyan)' }}>
                <span style={{ display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
                  <GitCommit size={15} /> Incident Evolution & Event Chain
                </span>
                <span style={{ fontSize: '0.75rem', fontWeight: 500, color: 'var(--text-muted)' }}>
                  {incident.timeline.length} Chronological Phases
                </span>
              </h4>
              <div style={{ position: 'relative', paddingLeft: '1.25rem', marginTop: '0.85rem', display: 'flex', flexDirection: 'column', gap: '1.1rem', borderLeft: '2px solid rgba(56, 189, 248, 0.25)', marginLeft: '0.5rem' }}>
                {incident.timeline.map((milestone, idx) => {
                  const phaseLabels: Record<string, { label: string; color: string; bg: string }> = {
                    initial_report: { label: 'Initial Report', color: '#38bdf8', bg: 'rgba(56, 189, 248, 0.15)' },
                    technical_disclosure: { label: 'Technical Disclosure', color: '#c084fc', bg: 'rgba(192, 132, 252, 0.15)' },
                    impact_escalation: { label: 'Impact Escalation', color: '#f87171', bg: 'rgba(248, 113, 113, 0.15)' },
                    investigation: { label: 'Investigation', color: '#fbbf24', bg: 'rgba(251, 191, 36, 0.15)' },
                    regulatory_action: { label: 'Regulatory Action', color: '#fb923c', bg: 'rgba(251, 146, 60, 0.15)' },
                    legal_settlement: { label: 'Legal Settlement', color: '#34d399', bg: 'rgba(52, 211, 153, 0.15)' },
                    remediation: { label: 'Remediation', color: '#2dd4bf', bg: 'rgba(45, 212, 191, 0.15)' },
                    follow_up: { label: 'Follow-Up Report', color: '#94a3b8', bg: 'rgba(148, 163, 184, 0.15)' }
                  };
                  const phaseInfo = phaseLabels[milestone.phase] || { label: (milestone.phase || 'Milestone').replace(/_/g, ' '), color: '#94a3b8', bg: 'rgba(148, 163, 184, 0.15)' };
                  
                  return (
                    <div key={idx} style={{ position: 'relative' }}>
                      {/* Timeline Node Dot */}
                      <div style={{
                        position: 'absolute',
                        left: '-1.62rem',
                        top: '0.22rem',
                        width: '10px',
                        height: '10px',
                        borderRadius: '50%',
                        backgroundColor: phaseInfo.color,
                        boxShadow: `0 0 6px ${phaseInfo.color}`
                      }} />
                      
                      <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', flexWrap: 'wrap', marginBottom: '0.25rem' }}>
                        <span style={{ fontSize: '0.8rem', fontWeight: 600, color: 'var(--text-main)', fontFamily: 'monospace' }}>
                          {milestone.date}
                        </span>
                        <span style={{
                          fontSize: '0.675rem',
                          fontWeight: 600,
                          padding: '0.15rem 0.45rem',
                          borderRadius: '4px',
                          color: phaseInfo.color,
                          backgroundColor: phaseInfo.bg,
                          textTransform: 'uppercase',
                          letterSpacing: '0.03em'
                        }}>
                          {phaseInfo.label}
                        </span>
                      </div>

                      <div style={{ fontSize: '0.875rem', fontWeight: 600, color: 'var(--text-main)', marginBottom: '0.25rem', lineHeight: 1.3 }}>
                        {milestone.title}
                      </div>

                      {milestone.summary_delta && (
                        <p style={{ fontSize: '0.8rem', color: 'var(--text-dim)', lineHeight: 1.45, margin: '0 0 0.35rem 0' }}>
                          {milestone.summary_delta}
                        </p>
                      )}

                      {milestone.source_url && (
                        <a
                          href={sanitizeExternalUrl(milestone.source_url)}
                          target="_blank"
                          rel="noopener noreferrer"
                          style={{
                            fontSize: '0.75rem',
                            color: 'var(--accent-cyan)',
                            display: 'inline-flex',
                            alignItems: 'center',
                            gap: '0.25rem',
                            textDecoration: 'none'
                          }}
                        >
                          View Milestone Source <ExternalLink size={11} />
                        </a>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {incident.failure_mode && (
            <div className="detail-section" style={{ borderColor: 'rgba(239, 68, 68, 0.3)' }}>
              <h4 style={{ color: '#fca5a5', display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
                <AlertTriangle size={14} /> Causal Failure Mode & Mechanism
              </h4>
              <p style={{ fontSize: '0.85rem', color: 'var(--text-main)', lineHeight: 1.5 }}>{incident.failure_mode}</p>
            </div>
          )}

          <div className="detail-section">
            <h4>MIT AI Risk & Regulatory Taxonomy</h4>
            <div className="drawer-taxonomy-grid">
              <div>
                <span style={{ color: 'var(--text-muted)' }}>Lifecycle Phase:</span>
                <p style={{ fontWeight: 500 }}>{incident.lifecycle_phase?.replace(/_/g, ' ')}</p>
              </div>
              <div>
                <span style={{ color: 'var(--text-muted)' }}>System Classification:</span>
                <p style={{ fontWeight: 500 }}>{incident.system_classification?.replace(/_/g, ' ')}</p>
              </div>
              <div>
                <span style={{ color: 'var(--text-muted)' }}>NIST AI RMF 1.0 Function:</span>
                <p style={{ fontWeight: 600, color: 'var(--accent-cyan)' }}>{incident.nist_ai_rmf_function || (incident as any).taxonomy?.nist_ai_rmf_function || 'MAP'}</p>
              </div>
              <div>
                <span style={{ color: 'var(--text-muted)' }}>ISO/IEC 42001 Category:</span>
                <p style={{ fontWeight: 600, color: 'var(--accent-purple)' }}>{(incident.iso_42001_category || (incident as any).taxonomy?.iso_42001_category || 'System_Impact').replace(/_/g, ' ')}</p>
              </div>
              <div>
                <span style={{ color: 'var(--text-muted)' }}>Intent:</span>
                <p style={{ fontWeight: 500 }}>{incident.intent?.replace(/_/g, ' ') || 'N/A'}</p>
              </div>
              <div>
                <span style={{ color: 'var(--text-muted)' }}>Primary Purpose:</span>
                <p style={{ fontWeight: 500 }}>{incident.primary_purpose?.replace(/_/g, ' ') || 'N/A'}</p>
              </div>
              <div>
                <span style={{ color: 'var(--text-muted)' }}>Harm Domain:</span>
                <p style={{ fontWeight: 500 }}>{incident.harm_domain?.replace(/_/g, ' ')}</p>
              </div>
              <div>
                <span style={{ color: 'var(--text-muted)' }}>Harm Type:</span>
                <p style={{ fontWeight: 500 }}>{incident.harm_type?.replace(/_/g, ' ') || 'N/A'}</p>
              </div>
              <div>
                <span style={{ color: 'var(--text-muted)' }}>Root Cause Category:</span>
                <p style={{ fontWeight: 500 }}>{incident.root_cause_category}</p>
              </div>
              <div>
                <span style={{ color: 'var(--text-muted)' }}>Subtype:</span>
                <p style={{ fontWeight: 500 }}>{incident.root_cause_subtype || 'N/A'}</p>
              </div>
              {incident.alleged_incident_date && (
                <div>
                  <span style={{ color: 'var(--text-muted)' }}>Alleged Incident Date:</span>
                  <p style={{ fontWeight: 500, color: 'var(--accent-cyan)' }}>{incident.alleged_incident_date}</p>
                </div>
              )}
            </div>
          </div>

          {incident.affected_parties && incident.affected_parties.length > 0 && (
            <div className="detail-section">
              <h4>Affected Entities & Systems</h4>
              <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap' }}>
                {incident.affected_parties.map((party, idx) => (
                  <span
                    key={idx}
                    style={{
                      background: 'rgba(59, 130, 246, 0.15)',
                      color: 'var(--accent-cyan)',
                      padding: '0.2rem 0.5rem',
                      borderRadius: '4px',
                      fontSize: '0.8rem'
                    }}
                  >
                    {party}
                  </span>
                ))}
              </div>
            </div>
          )}

          {connectedEdges.length > 0 && (
            <div className="detail-section">
              <h4>Knowledge Graph Causal Connections ({connectedEdges.length})</h4>
              <div style={{ display: 'flex', flexDirection: 'column', gap: '0.5rem' }}>
                {connectedEdges.map((edge) => {
                  const relatedId = edge.source_id === incident.incident_id ? edge.target_id : edge.source_id;
                  const relatedInc = incidentMap.get(relatedId);
                  if (!relatedInc) return null;

                  return (
                    <div
                      key={edge.edge_id}
                      onClick={() => onSelectRelated(relatedInc)}
                      style={{
                        padding: '0.5rem',
                        background: 'rgba(255, 255, 255, 0.03)',
                        borderRadius: '6px',
                        cursor: 'pointer',
                        display: 'flex',
                        justifyContent: 'space-between',
                        alignItems: 'center'
                      }}
                    >
                      <div>
                        <span className="badge" style={{ backgroundColor: 'rgba(139, 92, 246, 0.2)', color: '#c084fc' }}>
                          {edge.relation_type}
                        </span>
                        <p style={{ fontSize: '0.85rem', fontWeight: 500, marginTop: '0.2rem' }}>{relatedInc.title}</p>
                      </div>
                      <ChevronRight size={16} style={{ color: 'var(--text-muted)' }} />
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {incident.source_urls && incident.source_urls.length > 0 && (
            <div className="detail-section">
              <h4>Source Evidence Links</h4>
              <ul style={{ listStyle: 'none', padding: 0, margin: 0, display: 'flex', flexDirection: 'column', gap: '0.4rem' }}>
                {incident.source_urls.map((url, idx) => (
                  <li key={idx}>
                    <a
                      href={sanitizeExternalUrl(url)}
                      target="_blank"
                      rel="noopener noreferrer"
                      style={{
                        color: 'var(--accent-blue)',
                        fontSize: '0.825rem',
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: '0.3rem',
                        wordBreak: 'break-all'
                      }}
                    >
                      <ExternalLink size={12} /> {url}
                    </a>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
