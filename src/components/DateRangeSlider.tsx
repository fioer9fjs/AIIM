import React, { useMemo } from 'react';
import { ChevronLeft, ChevronRight } from 'lucide-react';

interface DateRangeSliderProps {
  availableDates: string[]; // Sorted ascending e.g. ["2025-08-01", ..., "2026-08-16"]
  selectedRange: [string, string]; // [startDate, endDate]
  onRangeChange: (range: [string, string]) => void;
}

export const DateRangeSlider: React.FC<DateRangeSliderProps> = ({
  availableDates,
  selectedRange,
  onRangeChange
}) => {
  if (!availableDates || availableDates.length === 0) {
    return null;
  }

  const minIndex = 0;
  const maxIndex = availableDates.length - 1;

  const startIndex = useMemo(() => {
    const idx = availableDates.indexOf(selectedRange[0]);
    return idx !== -1 ? idx : 0;
  }, [availableDates, selectedRange]);

  const endIndex = useMemo(() => {
    const idx = availableDates.indexOf(selectedRange[1]);
    return idx !== -1 ? idx : maxIndex;
  }, [availableDates, selectedRange, maxIndex]);

  const isSingleDay = selectedRange[0] === selectedRange[1];

  // 1-Day Step Handlers
  const stepPreviousDay = () => {
    const prevIdx = Math.max(0, startIndex - 1);
    const nextEndIdx = isSingleDay ? prevIdx : Math.max(prevIdx, endIndex);
    onRangeChange([availableDates[prevIdx], availableDates[nextEndIdx]]);
  };

  const stepNextDay = () => {
    const nextEndIdx = Math.min(maxIndex, endIndex + 1);
    const nextStartIdx = isSingleDay ? nextEndIdx : Math.min(nextEndIdx, startIndex);
    onRangeChange([availableDates[nextStartIdx], availableDates[nextEndIdx]]);
  };

  // Calculate percentages for visual track bar
  const startPercent = maxIndex > 0 ? (startIndex / maxIndex) * 100 : 0;
  const endPercent = maxIndex > 0 ? (endIndex / maxIndex) * 100 : 100;
  const activeWidth = Math.max(0, endPercent - startPercent);

  const isLatestDayActive = isSingleDay && selectedRange[0] === availableDates[maxIndex];
  const isLast7DaysActive = !isSingleDay && endIndex === maxIndex && startIndex === Math.max(0, maxIndex - 6);
  const isLast30DaysActive = !isSingleDay && endIndex === maxIndex && startIndex === Math.max(0, maxIndex - 29);
  const isAllTimeActive = maxIndex > 0 && startIndex === 0 && endIndex === maxIndex;

  // Handlers for Slider Range Inputs
  const handleStartSlider = (e: React.ChangeEvent<HTMLInputElement>) => {
    const val = parseInt(e.target.value, 10);
    const newStartIdx = Math.min(val, endIndex);
    onRangeChange([availableDates[newStartIdx], availableDates[endIndex]]);
  };

  const handleEndSlider = (e: React.ChangeEvent<HTMLInputElement>) => {
    const val = parseInt(e.target.value, 10);
    const newEndIdx = Math.max(val, startIndex);
    onRangeChange([availableDates[startIndex], availableDates[newEndIdx]]);
  };

  // Handlers for Direct Date Pickers
  const handleStartDatePicker = (e: React.ChangeEvent<HTMLInputElement>) => {
    const val = e.target.value;
    if (!val) return;
    if (val <= selectedRange[1]) {
      onRangeChange([val, selectedRange[1]]);
    }
  };

  const handleEndDatePicker = (e: React.ChangeEvent<HTMLInputElement>) => {
    const val = e.target.value;
    if (!val) return;
    if (val >= selectedRange[0]) {
      onRangeChange([selectedRange[0], val]);
    }
  };

  // Presets
  const setLatestDay = () => {
    const latest = availableDates[maxIndex];
    onRangeChange([latest, latest]);
  };

  const setLast7Days = () => {
    const endIdx = maxIndex;
    const startIdx = Math.max(0, maxIndex - 6);
    onRangeChange([availableDates[startIdx], availableDates[endIdx]]);
  };

  const setLast30Days = () => {
    const endIdx = maxIndex;
    const startIdx = Math.max(0, maxIndex - 29);
    onRangeChange([availableDates[startIdx], availableDates[endIdx]]);
  };

  const setAllTime = () => {
    onRangeChange([availableDates[0], availableDates[maxIndex]]);
  };

  return (
    <div className="date-range-slider">

      {/* TOP ROW: Explicit Date Picker Inputs with 1-Day Arrow Controls + Presets */}
      <div className="date-range-top-row">

        <div className="date-range-controls">
          {/* Step 1 Day Backward Arrow */}
          <button
            type="button"
            onClick={stepPreviousDay}
            disabled={startIndex === 0}
            className="date-range-step-btn"
            style={{
              color: startIndex === 0 ? 'rgba(255,255,255,0.25)' : 'var(--accent-cyan)',
              cursor: startIndex === 0 ? 'not-allowed' : 'pointer'
            }}
            title="Step 1 day backward (<)"
            aria-label="Step 1 day backward"
          >
            <ChevronLeft size={14} aria-hidden="true" />
          </button>

          {/* Start Date Input Box with Strict YYYY-MM-DD Text Overlay */}
          <div style={{ position: 'relative', display: 'inline-flex', alignItems: 'center' }}>
            <span
              className="date-range-date-pill"
              style={{ color: 'var(--accent-cyan)' }}
            >
              {selectedRange[0]}
            </span>
            <input
              type="date"
              value={selectedRange[0]}
              min={availableDates[0]}
              max={selectedRange[1]}
              onChange={handleStartDatePicker}
              aria-label="Start date"
              style={{
                position: 'absolute',
                top: 0,
                left: 0,
                width: '100%',
                height: '100%',
                opacity: 0,
                cursor: 'pointer',
                colorScheme: 'dark'
              }}
            />
          </div>

          <span style={{ fontSize: '0.75rem', color: 'var(--text-muted)', fontWeight: 600 }}>to</span>

          {/* End Date Input Box with Strict YYYY-MM-DD Text Overlay */}
          <div style={{ position: 'relative', display: 'inline-flex', alignItems: 'center' }}>
            <span
              className="date-range-date-pill"
              style={{ color: 'var(--accent-purple)' }}
            >
              {selectedRange[1]}
            </span>
            <input
              type="date"
              value={selectedRange[1]}
              min={selectedRange[0]}
              max={availableDates[maxIndex]}
              onChange={handleEndDatePicker}
              aria-label="End date"
              style={{
                position: 'absolute',
                top: 0,
                left: 0,
                width: '100%',
                height: '100%',
                opacity: 0,
                cursor: 'pointer',
                colorScheme: 'dark'
              }}
            />
          </div>

          {/* Step 1 Day Forward Arrow */}
          <button
            type="button"
            onClick={stepNextDay}
            disabled={endIndex === maxIndex}
            className="date-range-step-btn"
            style={{
              color: endIndex === maxIndex ? 'rgba(255,255,255,0.25)' : 'var(--accent-purple)',
              cursor: endIndex === maxIndex ? 'not-allowed' : 'pointer'
            }}
            title="Step 1 day forward (>)"
            aria-label="Step 1 day forward"
          >
            <ChevronRight size={14} aria-hidden="true" />
          </button>
        </div>

        {/* Quick Presets Buttons */}
        <div className="date-range-presets">
          <button
            type="button"
            onClick={setLatestDay}
            className={`tab-button date-range-preset-btn ${isLatestDayActive ? 'active' : ''}`}
            aria-pressed={isLatestDayActive}
            title="Jump to latest completed day (Yesterday)"
          >
            Yesterday
          </button>
          <button
            type="button"
            onClick={setLast7Days}
            className={`tab-button date-range-preset-btn ${isLast7DaysActive ? 'active' : ''}`}
            aria-pressed={isLast7DaysActive}
            title="Select last 7 days"
          >
            7D
          </button>
          <button
            type="button"
            onClick={setLast30Days}
            className={`tab-button date-range-preset-btn ${isLast30DaysActive ? 'active' : ''}`}
            aria-pressed={isLast30DaysActive}
            title="Select last 30 days"
          >
            30D
          </button>
          <button
            type="button"
            onClick={setAllTime}
            className={`tab-button date-range-preset-btn ${isAllTimeActive ? 'active' : ''}`}
            aria-pressed={isAllTimeActive}
            title="Show all time"
          >
            All
          </button>
        </div>

      </div>

      {/* BOTTOM ROW: Visual Double-Slider Timeline Track */}
      <div className="date-range-track">
        {/* Background Track Line */}
        <div style={{ position: 'absolute', width: '100%', height: '4px', background: 'rgba(255,255,255,0.1)', borderRadius: '2px' }} />

        {/* Highlighted Active Range Bar */}
        <div
          style={{
            position: 'absolute',
            left: `${startPercent}%`,
            width: `${activeWidth}%`,
            height: '4px',
            background: 'linear-gradient(to right, var(--accent-cyan), var(--accent-purple))',
            borderRadius: '2px',
            zIndex: 1
          }}
        />

        {/* Start Handle Input */}
        <input
          type="range"
          min={minIndex}
          max={maxIndex}
          value={startIndex}
          onChange={handleStartSlider}
          aria-label="Start date range handle"
          style={{
            position: 'absolute',
            width: '100%',
            appearance: 'none',
            background: 'transparent',
            pointerEvents: 'none',
            zIndex: 3,
            margin: 0
          }}
          title={`Start Date: ${availableDates[startIndex]}`}
        />

        {/* End Handle Input */}
        <input
          type="range"
          min={minIndex}
          max={maxIndex}
          value={endIndex}
          onChange={handleEndSlider}
          aria-label="End date range handle"
          style={{
            position: 'absolute',
            width: '100%',
            appearance: 'none',
            background: 'transparent',
            pointerEvents: 'none',
            zIndex: 4,
            margin: 0
          }}
          title={`End Date: ${availableDates[endIndex]}`}
        />
      </div>

    </div>
  );
};
