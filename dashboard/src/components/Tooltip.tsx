'use client';

import { useState, useRef, useEffect } from 'react';
import {
  TooltipCategory,
  getFullTooltip,
  STRATEGY_TOOLTIPS,
  METRIC_TOOLTIPS,
  FAMILY_TOOLTIPS,
  PHASE_TOOLTIPS,
  StrategyTooltip,
  MetricTooltip,
  FamilyTooltip,
  PhaseTooltip,
} from '@/lib/tooltips';

// =============================================================================
// TOOLTIP COMPONENT
// =============================================================================

interface TooltipProps {
  category: TooltipCategory;
  itemKey: string;
  children: React.ReactNode;
  position?: 'top' | 'bottom' | 'left' | 'right';
  showIcon?: boolean;
}

export function Tooltip({
  category,
  itemKey,
  children,
  position = 'top',
  showIcon = false,
}: TooltipProps) {
  const [show, setShow] = useState(false);
  const [coords, setCoords] = useState({ x: 0, y: 0 });
  const triggerRef = useRef<HTMLSpanElement>(null);
  const tooltipRef = useRef<HTMLDivElement>(null);

  const tooltip = getFullTooltip(category, itemKey);

  useEffect(() => {
    if (show && triggerRef.current) {
      const rect = triggerRef.current.getBoundingClientRect();
      setCoords({
        x: rect.left + rect.width / 2,
        y: position === 'bottom' ? rect.bottom : rect.top,
      });
    }
  }, [show, position]);

  if (!tooltip) {
    return <>{children}</>;
  }

  return (
    <>
      <span
        ref={triggerRef}
        className="inline-flex items-center gap-1 cursor-help"
        onMouseEnter={() => setShow(true)}
        onMouseLeave={() => setShow(false)}
      >
        {children}
        {showIcon && (
          <svg
            className="w-3.5 h-3.5 text-ralph-muted hover:text-ralph-accent transition-colors"
            fill="none"
            viewBox="0 0 24 24"
            stroke="currentColor"
          >
            <path
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeWidth={2}
              d="M13 16h-1v-4h-1m1-4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z"
            />
          </svg>
        )}
      </span>

      {show && (
        <TooltipPortal>
          <div
            ref={tooltipRef}
            className={`
              fixed z-50 max-w-sm p-4 rounded-lg shadow-xl
              bg-ralph-card border border-ralph-border
              text-sm text-ralph-text
              animate-in fade-in-0 zoom-in-95 duration-150
              ${position === 'bottom' ? 'mt-2' : '-translate-y-full -mt-2'}
            `}
            style={{
              left: coords.x,
              top: coords.y,
              transform: `translateX(-50%) ${position === 'bottom' ? '' : 'translateY(-100%)'}`,
            }}
          >
            <TooltipContent category={category} tooltip={tooltip} />
            {/* Arrow */}
            <div
              className={`
                absolute left-1/2 -translate-x-1/2 
                border-8 border-transparent
                ${position === 'bottom' 
                  ? '-top-4 border-b-ralph-card' 
                  : '-bottom-4 border-t-ralph-card'
                }
              `}
            />
          </div>
        </TooltipPortal>
      )}
    </>
  );
}

// =============================================================================
// TOOLTIP PORTAL (for proper z-index stacking)
// =============================================================================

function TooltipPortal({ children }: { children: React.ReactNode }) {
  const [mounted, setMounted] = useState(false);

  useEffect(() => {
    setMounted(true);
  }, []);

  if (!mounted) return null;

  // Render to body for proper stacking
  if (typeof document !== 'undefined') {
    return <>{children}</>;
  }
  return null;
}

// =============================================================================
// TOOLTIP CONTENT RENDERERS
// =============================================================================

interface TooltipContentProps {
  category: TooltipCategory;
  tooltip: StrategyTooltip | MetricTooltip | FamilyTooltip | PhaseTooltip;
}

function TooltipContent({ category, tooltip }: TooltipContentProps) {
  switch (category) {
    case 'strategies':
      return <StrategyTooltipContent tooltip={tooltip as StrategyTooltip} />;
    case 'metrics':
      return <MetricTooltipContent tooltip={tooltip as MetricTooltip} />;
    case 'families':
      return <FamilyTooltipContent tooltip={tooltip as FamilyTooltip} />;
    case 'phases':
      return <PhaseTooltipContent tooltip={tooltip as PhaseTooltip} />;
    default:
      return null;
  }
}

function StrategyTooltipContent({ tooltip }: { tooltip: StrategyTooltip }) {
  return (
    <div className="space-y-2">
      <div className="flex items-center gap-2">
        <span className="text-ralph-accent font-semibold">{tooltip.title}</span>
        <span className="text-xs px-2 py-0.5 bg-ralph-bg rounded text-ralph-muted">
          {tooltip.category}
        </span>
      </div>
      <p className="text-ralph-muted text-xs leading-relaxed">{tooltip.description}</p>
      <div className="pt-2 border-t border-ralph-border space-y-1">
        <div className="text-xs">
          <span className="text-green-400">When it works:</span>{' '}
          <span className="text-ralph-muted">{tooltip.whenItWorks}</span>
        </div>
        <div className="text-xs">
          <span className="text-red-400">When it fails:</span>{' '}
          <span className="text-ralph-muted">{tooltip.whenItFails}</span>
        </div>
      </div>
      <div className="flex flex-wrap gap-1 pt-1">
        {tooltip.bestFor.map((inst) => (
          <span
            key={inst}
            className="text-xs px-1.5 py-0.5 bg-blue-900/30 text-blue-400 rounded"
          >
            {inst}
          </span>
        ))}
      </div>
    </div>
  );
}

function MetricTooltipContent({ tooltip }: { tooltip: MetricTooltip }) {
  return (
    <div className="space-y-2">
      <span className="text-ralph-accent font-semibold">{tooltip.title}</span>
      <p className="text-ralph-muted text-xs leading-relaxed">{tooltip.description}</p>
      {tooltip.calculation && (
        <div className="text-xs bg-ralph-bg rounded p-2 font-mono text-ralph-muted">
          {tooltip.calculation}
        </div>
      )}
      <div className="flex flex-wrap gap-3 pt-1">
        {tooltip.goodValue && (
          <span className="text-xs">
            <span className="text-green-400">Good:</span>{' '}
            <span className="text-ralph-muted">{tooltip.goodValue}</span>
          </span>
        )}
        {tooltip.warningValue && (
          <span className="text-xs">
            <span className="text-yellow-400">Warning:</span>{' '}
            <span className="text-ralph-muted">{tooltip.warningValue}</span>
          </span>
        )}
      </div>
      {tooltip.warning && (
        <p className="text-xs text-yellow-400/80 italic">{tooltip.warning}</p>
      )}
    </div>
  );
}

function FamilyTooltipContent({ tooltip }: { tooltip: FamilyTooltip }) {
  return (
    <div className="space-y-2">
      <span className="text-ralph-accent font-semibold">{tooltip.title}</span>
      <p className="text-ralph-muted text-xs leading-relaxed">{tooltip.description}</p>
      <div className="pt-2 border-t border-ralph-border space-y-1 text-xs">
        <div>
          <span className="text-ralph-text">Volatility:</span>{' '}
          <span className="text-ralph-muted">{tooltip.volatilityProfile}</span>
        </div>
        <div>
          <span className="text-ralph-text">Hours:</span>{' '}
          <span className="text-ralph-muted">{tooltip.tradingHours}</span>
        </div>
      </div>
      <div className="flex flex-wrap gap-1 pt-1">
        {tooltip.instruments.map((inst) => (
          <span
            key={inst}
            className="text-xs px-1.5 py-0.5 bg-purple-900/30 text-purple-400 rounded"
          >
            {inst}
          </span>
        ))}
      </div>
    </div>
  );
}

function PhaseTooltipContent({ tooltip }: { tooltip: PhaseTooltip }) {
  return (
    <div className="space-y-2">
      <div className="flex items-center gap-2">
        <span className="text-ralph-accent font-semibold">{tooltip.title}</span>
        <span className={`text-xs px-2 py-0.5 rounded ${
          tooltip.difficulty.includes('Very Hard') ? 'bg-red-900/30 text-red-400' :
          tooltip.difficulty.includes('Hard') ? 'bg-yellow-900/30 text-yellow-400' :
          'bg-green-900/30 text-green-400'
        }`}>
          {tooltip.difficulty}
        </span>
      </div>
      <p className="text-ralph-muted text-xs leading-relaxed">{tooltip.description}</p>
      <div className="pt-2 border-t border-ralph-border">
        <div className="text-xs text-ralph-text mb-1">Rules:</div>
        <ul className="text-xs text-ralph-muted space-y-0.5">
          {tooltip.rules.map((rule, i) => (
            <li key={i} className="flex items-start gap-1">
              <span className="text-ralph-accent">•</span>
              {rule}
            </li>
          ))}
        </ul>
      </div>
      <div className="pt-2 border-t border-ralph-border">
        <div className="text-xs text-ralph-text mb-1">Pro Tips:</div>
        <ul className="text-xs text-ralph-muted space-y-0.5">
          {tooltip.tips.map((tip, i) => (
            <li key={i} className="flex items-start gap-1">
              <span className="text-green-400">+</span>
              {tip}
            </li>
          ))}
        </ul>
      </div>
    </div>
  );
}

// =============================================================================
// INLINE INFO ICON (for column headers)
// =============================================================================

interface InfoIconProps {
  category: TooltipCategory;
  itemKey: string;
}

export function InfoIcon({ category, itemKey }: InfoIconProps) {
  return (
    <Tooltip category={category} itemKey={itemKey} position="bottom">
      <svg
        className="w-3.5 h-3.5 text-ralph-muted hover:text-ralph-accent transition-colors cursor-help"
        fill="none"
        viewBox="0 0 24 24"
        stroke="currentColor"
      >
        <path
          strokeLinecap="round"
          strokeLinejoin="round"
          strokeWidth={2}
          d="M13 16h-1v-4h-1m1-4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z"
        />
      </svg>
    </Tooltip>
  );
}

// =============================================================================
// SIMPLE TOOLTIP (just shows a string, no fancy formatting)
// =============================================================================

interface SimpleTooltipProps {
  content: string;
  children: React.ReactNode;
  position?: 'top' | 'bottom';
}

export function SimpleTooltip({ content, children, position = 'top' }: SimpleTooltipProps) {
  const [show, setShow] = useState(false);
  const [coords, setCoords] = useState({ x: 0, y: 0 });
  const triggerRef = useRef<HTMLSpanElement>(null);

  useEffect(() => {
    if (show && triggerRef.current) {
      const rect = triggerRef.current.getBoundingClientRect();
      setCoords({
        x: rect.left + rect.width / 2,
        y: position === 'bottom' ? rect.bottom : rect.top,
      });
    }
  }, [show, position]);

  return (
    <>
      <span
        ref={triggerRef}
        className="cursor-help"
        onMouseEnter={() => setShow(true)}
        onMouseLeave={() => setShow(false)}
      >
        {children}
      </span>

      {show && (
        <div
          className={`
            fixed z-50 max-w-xs px-3 py-2 rounded-lg shadow-lg
            bg-ralph-card border border-ralph-border
            text-xs text-ralph-muted
            animate-in fade-in-0 zoom-in-95 duration-150
          `}
          style={{
            left: coords.x,
            top: coords.y,
            transform: `translateX(-50%) ${position === 'bottom' ? 'translateY(8px)' : 'translateY(-100%) translateY(-8px)'}`,
          }}
        >
          {content}
        </div>
      )}
    </>
  );
}

export default Tooltip;
