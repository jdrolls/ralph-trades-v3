/**
 * Strategy Icons Component
 * Hand-drawn Excalidraw-style icons for each strategy type
 */

import React from 'react';

export interface StrategyIconProps {
  size?: number;
  className?: string;
}

// Icon paths for each strategy type - these render inline for better performance
const strategyIcons: Record<string, React.FC<StrategyIconProps>> = {
  orb: ({ size = 60, className }) => (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 60 60" fill="none" width={size} height={size} className={className}>
      <g strokeLinecap="round" strokeLinejoin="round">
        <line x1="10" y1="40" x2="50" y2="40" stroke="#94a3b8" strokeWidth="1.5"/>
        <path d="M20 40 Q30 20 40 40" stroke="#22d3ee" strokeWidth="2.5" fill="none"/>
        <line x1="30" y1="15" x2="30" y2="22" stroke="#22d3ee" strokeWidth="1.5"/>
        <line x1="18" y1="22" x2="22" y2="27" stroke="#22d3ee" strokeWidth="1.5"/>
        <line x1="42" y1="22" x2="38" y2="27" stroke="#22d3ee" strokeWidth="1.5"/>
        <path d="M30 38 L30 28" stroke="#e5e7eb" strokeWidth="2"/>
        <polygon points="30,25 26,31 34,31" fill="#e5e7eb"/>
      </g>
    </svg>
  ),

  trend: ({ size = 60, className }) => (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 60 60" fill="none" width={size} height={size} className={className}>
      <g strokeLinecap="round" strokeLinejoin="round">
        <path d="M10 45 Q20 40 25 35 Q30 30 35 32 Q40 34 45 25 Q48 20 50 15" stroke="#22d3ee" strokeWidth="2.5" fill="none"/>
        <polygon points="52,12 46,18 52,20" fill="#22d3ee"/>
        <line x1="10" y1="48" x2="50" y2="30" stroke="#94a3b8" strokeWidth="1.5" strokeDasharray="3,2"/>
      </g>
    </svg>
  ),

  mean_reversion: ({ size = 60, className }) => (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 60 60" fill="none" width={size} height={size} className={className}>
      <g strokeLinecap="round" strokeLinejoin="round">
        <line x1="10" y1="30" x2="50" y2="30" stroke="#94a3b8" strokeWidth="1.5" strokeDasharray="3,2"/>
        <path d="M15 30 Q20 15 30 12" stroke="#e5e7eb" strokeWidth="2" fill="none"/>
        <path d="M30 12 Q35 20 35 28" stroke="#22d3ee" strokeWidth="2.5" fill="none"/>
        <polygon points="35,30 31,24 39,24" fill="#22d3ee"/>
        <path d="M25 42 Q30 48 35 42" stroke="#22d3ee" strokeWidth="1.5" fill="none"/>
        <circle cx="25" cy="42" r="3" stroke="#e5e7eb" strokeWidth="1.5" fill="none"/>
        <circle cx="35" cy="42" r="3" stroke="#e5e7eb" strokeWidth="1.5" fill="none"/>
      </g>
    </svg>
  ),

  donchian: ({ size = 60, className }) => (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 60 60" fill="none" width={size} height={size} className={className}>
      <g strokeLinecap="round" strokeLinejoin="round">
        <path d="M10 15 Q20 12 30 15 Q40 18 50 15" stroke="#22d3ee" strokeWidth="2"/>
        <path d="M10 45 Q20 48 30 45 Q40 42 50 45" stroke="#22d3ee" strokeWidth="2"/>
        <path d="M12 40 L18 20 L25 42 L32 18 L40 40 L48 22" stroke="#e5e7eb" strokeWidth="2" fill="none"/>
        <circle cx="18" cy="18" r="2" fill="#22d3ee"/>
        <circle cx="32" cy="17" r="2" fill="#22d3ee"/>
        <circle cx="25" cy="44" r="2" fill="#22d3ee"/>
      </g>
    </svg>
  ),

  value_area: ({ size = 60, className }) => (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 60 60" fill="none" width={size} height={size} className={className}>
      <g strokeLinecap="round" strokeLinejoin="round">
        <path d="M8 50 Q15 48 20 40 Q25 25 30 15 Q35 25 40 40 Q45 48 52 50" stroke="#e5e7eb" strokeWidth="2" fill="none"/>
        <path d="M20 40 Q25 25 30 15 Q35 25 40 40 L40 50 L20 50 Z" stroke="#22d3ee" strokeWidth="1.5" fill="#22d3ee" fillOpacity="0.2"/>
        <line x1="20" y1="40" x2="20" y2="52" stroke="#22d3ee" strokeWidth="1.5"/>
        <line x1="40" y1="40" x2="40" y2="52" stroke="#22d3ee" strokeWidth="1.5"/>
        <line x1="30" y1="15" x2="30" y2="52" stroke="#22d3ee" strokeWidth="1.5" strokeDasharray="2,2"/>
      </g>
    </svg>
  ),

  keltner: ({ size = 60, className }) => (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 60 60" fill="none" width={size} height={size} className={className}>
      <g strokeLinecap="round" strokeLinejoin="round">
        <path d="M10 30 Q20 28 30 30 Q40 32 50 30" stroke="#e5e7eb" strokeWidth="2"/>
        <path d="M10 18 Q20 15 30 18 Q40 21 50 18" stroke="#22d3ee" strokeWidth="1.5"/>
        <path d="M10 42 Q20 45 30 42 Q40 39 50 42" stroke="#22d3ee" strokeWidth="1.5"/>
        <line x1="25" y1="20" x2="25" y2="40" stroke="#94a3b8" strokeWidth="1" strokeDasharray="2,2"/>
        <text x="23" y="52" fontSize="7" fill="#94a3b8" fontFamily="monospace">ATR</text>
        <path d="M10 18 Q20 15 30 18 Q40 21 50 18 L50 42 Q40 39 30 42 Q20 45 10 42 Z" fill="#22d3ee" fillOpacity="0.1"/>
      </g>
    </svg>
  ),

  bb_squeeze: ({ size = 60, className }) => (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 60 60" fill="none" width={size} height={size} className={className}>
      <g strokeLinecap="round" strokeLinejoin="round">
        <path d="M10 25 Q15 22 20 28 Q25 22 28 28" stroke="#e5e7eb" strokeWidth="1.5" fill="none"/>
        <path d="M10 35 Q15 38 20 32 Q25 38 28 32" stroke="#e5e7eb" strokeWidth="1.5" fill="none"/>
        <rect x="28" y="26" width="8" height="8" stroke="#22d3ee" strokeWidth="2" fill="#22d3ee" fillOpacity="0.2"/>
        <path d="M36 27 L42 15 L48 12" stroke="#22d3ee" strokeWidth="2.5" fill="none"/>
        <path d="M36 33 L42 45 L48 48" stroke="#22d3ee" strokeWidth="2.5" fill="none"/>
        <polygon points="50,10 44,14 48,18" fill="#22d3ee"/>
        <polygon points="50,50 44,46 48,42" fill="#22d3ee"/>
        <circle cx="32" cy="30" r="2" fill="#22d3ee"/>
      </g>
    </svg>
  ),

  stoch_pop: ({ size = 60, className }) => (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 60 60" fill="none" width={size} height={size} className={className}>
      <g strokeLinecap="round" strokeLinejoin="round">
        <rect x="10" y="42" width="40" height="10" stroke="#94a3b8" strokeWidth="1" fill="#94a3b8" fillOpacity="0.1"/>
        <text x="12" y="50" fontSize="6" fill="#94a3b8" fontFamily="monospace">20</text>
        <path d="M12 48 Q18 46 24 44 Q28 42 30 35 Q32 25 35 15" stroke="#22d3ee" strokeWidth="2.5" fill="none"/>
        <circle cx="35" cy="15" r="3" fill="#22d3ee"/>
        <line x1="35" y1="8" x2="35" y2="5" stroke="#22d3ee" strokeWidth="1.5"/>
        <line x1="42" y1="15" x2="45" y2="15" stroke="#22d3ee" strokeWidth="1.5"/>
        <line x1="40" y1="10" x2="43" y2="7" stroke="#22d3ee" strokeWidth="1.5"/>
        <line x1="40" y1="20" x2="43" y2="23" stroke="#22d3ee" strokeWidth="1.5"/>
        <path d="M12 46 Q20 42 28 38 Q32 34 38 25" stroke="#e5e7eb" strokeWidth="1.5" strokeDasharray="2,2" fill="none"/>
      </g>
    </svg>
  ),

  session_momentum: ({ size = 60, className }) => (
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 60 60" fill="none" width={size} height={size} className={className}>
      <g strokeLinecap="round" strokeLinejoin="round">
        <circle cx="30" cy="30" r="20" stroke="#e5e7eb" strokeWidth="2" fill="none"/>
        <line x1="30" y1="12" x2="30" y2="15" stroke="#94a3b8" strokeWidth="1.5"/>
        <line x1="30" y1="45" x2="30" y2="48" stroke="#94a3b8" strokeWidth="1.5"/>
        <line x1="12" y1="30" x2="15" y2="30" stroke="#94a3b8" strokeWidth="1.5"/>
        <line x1="45" y1="30" x2="48" y2="30" stroke="#94a3b8" strokeWidth="1.5"/>
        <line x1="30" y1="30" x2="30" y2="18" stroke="#e5e7eb" strokeWidth="2"/>
        <line x1="30" y1="30" x2="40" y2="35" stroke="#e5e7eb" strokeWidth="1.5"/>
        <path d="M42 22 L52 12" stroke="#22d3ee" strokeWidth="2.5"/>
        <polygon points="55,10 48,12 50,19" fill="#22d3ee"/>
        <line x1="38" y1="28" x2="44" y2="24" stroke="#22d3ee" strokeWidth="1.5"/>
        <line x1="40" y1="32" x2="46" y2="30" stroke="#22d3ee" strokeWidth="1.5"/>
        <circle cx="30" cy="30" r="3" fill="#22d3ee"/>
      </g>
    </svg>
  ),
};

// Map strategy_type_id to icon key
const strategyTypeMap: Record<string, string> = {
  'orb': 'orb',
  'trend': 'trend',
  'mean_reversion': 'mean_reversion',
  'donchian': 'donchian',
  'value_area': 'value_area',
  'keltner': 'keltner',
  'bb_squeeze': 'bb_squeeze',
  'stoch_pop': 'stoch_pop',
  'session_momentum': 'session_momentum',
};

export interface StrategyIconComponentProps extends StrategyIconProps {
  strategyType: string;
}

export const StrategyIcon: React.FC<StrategyIconComponentProps> = ({ 
  strategyType, 
  size = 60, 
  className 
}) => {
  const iconKey = strategyTypeMap[strategyType.toLowerCase()] || 'trend';
  const IconComponent = strategyIcons[iconKey];
  
  if (!IconComponent) {
    // Fallback to trend icon if type not found
    return strategyIcons.trend({ size, className });
  }
  
  return <IconComponent size={size} className={className} />;
};

// Export individual icons for direct use
export const OrbIcon = strategyIcons.orb;
export const TrendIcon = strategyIcons.trend;
export const MeanReversionIcon = strategyIcons.mean_reversion;
export const DonchianIcon = strategyIcons.donchian;
export const ValueAreaIcon = strategyIcons.value_area;
export const KeltnerIcon = strategyIcons.keltner;
export const BBSqueezeIcon = strategyIcons.bb_squeeze;
export const StochPopIcon = strategyIcons.stoch_pop;
export const SessionMomentumIcon = strategyIcons.session_momentum;

export default StrategyIcon;
