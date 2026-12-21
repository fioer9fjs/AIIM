import React from 'react';
import { ShieldAlert, Table, BarChart3, Globe, FileText, Info, FlaskConical } from 'lucide-react';
import { DateRangeSlider } from './DateRangeSlider';

export type ViewType = 'explorer' | 'map' | 'analytics' | 'briefing' | 'about' | 'research';

interface HeaderProps {
  currentView: ViewType;
  onViewChange: (view: ViewType) => void;
  operationalCount: number;
  researchCount: number;
  availableDates: string[];
  selectedRange: [string, string];
  onRangeChange: (range: [string, string]) => void;
}

export const Header: React.FC<HeaderProps> = ({
  currentView,
  onViewChange,
  operationalCount,
  researchCount,
  availableDates,
  selectedRange,
  onRangeChange
}) => {
  return (
    <>
      <header className="header">
        <div className="header-brand-row">
          {/* Logo Group */}
          <div
            className="logo-group"
            onClick={() => onViewChange('briefing')}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                onViewChange('briefing');
              }
            }}
            role="button"
            tabIndex={0}
            style={{ cursor: 'pointer', userSelect: 'none' }}
            title="Go to Home Briefing"
          >
            <ShieldAlert className="logo-icon" aria-hidden="true" />
            <div className="logo-text-wrap">
              <h1 className="logo-title">Global AI Incident Monitor</h1>
              <span className="logo-subtitle">
                {operationalCount} Incidents • {researchCount} Research Papers
              </span>
            </div>
          </div>

          {/* Global Date Range Slider Widget (Desktop) */}
          <div className="header-daterange">
            <DateRangeSlider
              availableDates={availableDates}
              selectedRange={selectedRange}
              onRangeChange={onRangeChange}
            />
          </div>

          {/* Compact About & Methodology Button (Mobile <= 768px) */}
          <button
            type="button"
            className={`mobile-about-btn ${currentView === 'about' ? 'active' : ''}`}
            onClick={() => onViewChange('about')}
            aria-current={currentView === 'about' ? 'page' : undefined}
            aria-label="About and Methodology"
          >
            <Info size={16} aria-hidden="true" />
            <span>About</span>
          </button>
        </div>

        <nav className="nav-tabs" aria-label="Primary navigation">
          <button
            type="button"
            className={`tab-button ${currentView === 'briefing' ? 'active' : ''}`}
            onClick={() => onViewChange('briefing')}
            aria-current={currentView === 'briefing' ? 'page' : undefined}
          >
            <FileText size={16} aria-hidden="true" /> Daily Briefing
          </button>
          <button
            type="button"
            className={`tab-button ${currentView === 'explorer' ? 'active' : ''}`}
            onClick={() => onViewChange('explorer')}
            aria-current={currentView === 'explorer' ? 'page' : undefined}
          >
            <Table size={16} aria-hidden="true" /> Incident Feed ({operationalCount})
          </button>
          <button
            type="button"
            className={`tab-button ${currentView === 'research' ? 'active' : ''}`}
            onClick={() => onViewChange('research')}
            aria-current={currentView === 'research' ? 'page' : undefined}
            style={currentView === 'research' ? { borderColor: 'var(--accent-purple)' } : {}}
          >
            <FlaskConical size={16} aria-hidden="true" /> Research Lab ({researchCount})
          </button>
          <button
            type="button"
            className={`tab-button ${currentView === 'map' ? 'active' : ''}`}
            onClick={() => onViewChange('map')}
            aria-current={currentView === 'map' ? 'page' : undefined}
          >
            <Globe size={16} aria-hidden="true" /> World Map
          </button>
          <button
            type="button"
            className={`tab-button ${currentView === 'analytics' ? 'active' : ''}`}
            onClick={() => onViewChange('analytics')}
            aria-current={currentView === 'analytics' ? 'page' : undefined}
          >
            <BarChart3 size={16} aria-hidden="true" /> Analytics
          </button>
          <button
            type="button"
            className={`tab-button ${currentView === 'about' ? 'active' : ''}`}
            onClick={() => onViewChange('about')}
            aria-current={currentView === 'about' ? 'page' : undefined}
          >
            <Info size={16} aria-hidden="true" /> About & Methodology
          </button>
        </nav>
      </header>

      {/* Fixed iOS-style Bottom Tab Bar (Mobile <= 768px) */}
      <nav className="mobile-bottom-nav" aria-label="Primary mobile navigation">
        <button
          type="button"
          className={`bottom-nav-item ${currentView === 'briefing' ? 'active' : ''}`}
          onClick={() => onViewChange('briefing')}
          aria-current={currentView === 'briefing' ? 'page' : undefined}
        >
          <FileText size={20} aria-hidden="true" />
          <span>Briefing</span>
        </button>
        <button
          type="button"
          className={`bottom-nav-item ${currentView === 'explorer' ? 'active' : ''}`}
          onClick={() => onViewChange('explorer')}
          aria-current={currentView === 'explorer' ? 'page' : undefined}
        >
          <Table size={20} aria-hidden="true" />
          <span>Feed</span>
        </button>
        <button
          type="button"
          className={`bottom-nav-item ${currentView === 'research' ? 'active' : ''}`}
          onClick={() => onViewChange('research')}
          aria-current={currentView === 'research' ? 'page' : undefined}
        >
          <FlaskConical size={20} aria-hidden="true" />
          <span>Lab</span>
        </button>
        <button
          type="button"
          className={`bottom-nav-item ${currentView === 'map' ? 'active' : ''}`}
          onClick={() => onViewChange('map')}
          aria-current={currentView === 'map' ? 'page' : undefined}
        >
          <Globe size={20} aria-hidden="true" />
          <span>Map</span>
        </button>
        <button
          type="button"
          className={`bottom-nav-item ${currentView === 'analytics' ? 'active' : ''}`}
          onClick={() => onViewChange('analytics')}
          aria-current={currentView === 'analytics' ? 'page' : undefined}
        >
          <BarChart3 size={20} aria-hidden="true" />
          <span>Stats</span>
        </button>
      </nav>
    </>
  );
};
