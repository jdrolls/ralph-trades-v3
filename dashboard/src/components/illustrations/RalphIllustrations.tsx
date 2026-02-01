/**
 * Ralph Visual Assets Components
 * Hand-drawn Excalidraw-style illustrations for the About Ralph page
 */

import React from 'react';

export interface IllustrationProps {
  className?: string;
  width?: number | string;
  height?: number | string;
}

/**
 * Ralph Hero Illustration
 * Shows Ralph the dog as a treasure hunter/explorer with charts and data
 */
export const RalphHero: React.FC<IllustrationProps> = ({ 
  className, 
  width = 400, 
  height = 300 
}) => (
  <svg 
    xmlns="http://www.w3.org/2000/svg" 
    viewBox="0 0 400 300" 
    fill="none"
    width={width}
    height={height}
    className={className}
  >
    <g strokeLinecap="round" strokeLinejoin="round">
      {/* Background data streams */}
      <path d="M20 250 Q60 230 100 245 Q140 260 180 240 Q220 220 260 235" stroke="#22d3ee" strokeWidth="2" opacity="0.3"/>
      <path d="M60 270 Q100 250 140 265 Q180 280 220 260 Q260 240 300 255" stroke="#22d3ee" strokeWidth="2" opacity="0.2"/>
      <path d="M300 200 L320 180 L340 210 L360 170 L380 190" stroke="#22d3ee" strokeWidth="2" opacity="0.4"/>
      
      {/* Chart elements behind Ralph */}
      <rect x="280" y="120" width="100" height="80" stroke="#94a3b8" strokeWidth="1.5" rx="4" opacity="0.5"/>
      <path d="M290 180 L310 160 L330 175 L350 140 L370 155" stroke="#22d3ee" strokeWidth="2"/>
      <circle cx="310" cy="160" r="3" fill="#22d3ee"/>
      <circle cx="350" cy="140" r="3" fill="#22d3ee"/>
      
      {/* Candlestick chart */}
      <g opacity="0.6">
        <line x1="30" y1="100" x2="30" y2="140" stroke="#94a3b8" strokeWidth="1"/>
        <rect x="26" y="110" width="8" height="20" stroke="#22d3ee" fill="none" strokeWidth="1.5"/>
        <line x1="50" y1="90" x2="50" y2="130" stroke="#94a3b8" strokeWidth="1"/>
        <rect x="46" y="95" width="8" height="25" stroke="#22d3ee" fill="none" strokeWidth="1.5"/>
        <line x1="70" y1="105" x2="70" y2="145" stroke="#94a3b8" strokeWidth="1"/>
        <rect x="66" y="115" width="8" height="15" stroke="#94a3b8" fill="none" strokeWidth="1.5"/>
      </g>
      
      {/* Ralph the Dog - Body */}
      <ellipse cx="200" cy="180" rx="55" ry="45" stroke="#e5e7eb" strokeWidth="2.5" fill="none"/>
      
      {/* Legs */}
      <path d="M155 200 Q150 230 145 250" stroke="#e5e7eb" strokeWidth="2.5"/>
      <path d="M175 210 Q170 235 165 255" stroke="#e5e7eb" strokeWidth="2.5"/>
      <path d="M225 210 Q230 235 235 255" stroke="#e5e7eb" strokeWidth="2.5"/>
      <path d="M245 200 Q250 230 255 250" stroke="#e5e7eb" strokeWidth="2.5"/>
      
      {/* Tail wagging */}
      <path d="M250 160 Q280 140 295 150 Q300 160 290 165" stroke="#e5e7eb" strokeWidth="2.5" fill="none"/>
      
      {/* Head */}
      <circle cx="140" cy="130" r="40" stroke="#e5e7eb" strokeWidth="2.5" fill="none"/>
      
      {/* Floppy ears */}
      <path d="M110 110 Q90 100 85 120 Q80 145 100 150" stroke="#e5e7eb" strokeWidth="2.5" fill="none"/>
      <path d="M165 100 Q185 85 195 100 Q200 120 180 125" stroke="#e5e7eb" strokeWidth="2.5" fill="none"/>
      
      {/* Snout */}
      <ellipse cx="110" cy="140" rx="18" ry="14" stroke="#e5e7eb" strokeWidth="2"/>
      <circle cx="105" cy="135" r="5" fill="#e5e7eb"/>
      
      {/* Eyes - excited/curious */}
      <circle cx="130" cy="120" r="8" stroke="#e5e7eb" strokeWidth="2"/>
      <circle cx="132" cy="118" r="3" fill="#22d3ee"/>
      <circle cx="155" cy="115" r="6" stroke="#e5e7eb" strokeWidth="2"/>
      <circle cx="156" cy="114" r="2" fill="#22d3ee"/>
      
      {/* Explorer hat */}
      <path d="M105 90 Q140 70 175 90" stroke="#22d3ee" strokeWidth="2.5"/>
      <ellipse cx="140" cy="92" rx="40" ry="8" stroke="#22d3ee" strokeWidth="2"/>
      <path d="M115 92 Q140 60 165 92" stroke="#22d3ee" strokeWidth="2" fill="none"/>
      
      {/* Magnifying glass Ralph is holding */}
      <circle cx="95" cy="210" r="20" stroke="#e5e7eb" strokeWidth="2.5"/>
      <circle cx="95" cy="210" r="16" stroke="#22d3ee" strokeWidth="1.5"/>
      <line x1="110" y1="225" x2="130" y2="250" stroke="#e5e7eb" strokeWidth="3"/>
      
      {/* Sparkles/discovery elements */}
      <g stroke="#22d3ee" strokeWidth="1.5">
        <path d="M60 60 L60 50 M55 55 L65 55"/>
        <path d="M320 80 L320 70 M315 75 L325 75"/>
        <path d="M280 260 L280 250 M275 255 L285 255"/>
        <circle cx="350" cy="100" r="2" fill="#22d3ee"/>
        <circle cx="40" cy="180" r="2" fill="#22d3ee"/>
      </g>
      
      {/* Data points floating */}
      <g fill="#22d3ee" opacity="0.6">
        <circle cx="260" cy="90" r="4"/>
        <circle cx="80" cy="200" r="3"/>
        <circle cx="330" cy="250" r="3"/>
      </g>
      
      {/* Collar with tag */}
      <path d="M155 165 Q140 175 125 165" stroke="#22d3ee" strokeWidth="3"/>
      <circle cx="140" cy="175" r="6" stroke="#22d3ee" strokeWidth="2"/>
      <text x="137" y="178" fontSize="6" fill="#22d3ee" fontFamily="monospace">R</text>
    </g>
  </svg>
);

/**
 * Discovery Loop Diagram
 * Shows Ralph's learning cycle: EXPLORE → BACKTEST → VALIDATE → LEARN → repeat
 */
export const DiscoveryLoop: React.FC<IllustrationProps> = ({ 
  className, 
  width = 400, 
  height = 400 
}) => (
  <svg 
    xmlns="http://www.w3.org/2000/svg" 
    viewBox="0 0 400 400" 
    fill="none"
    width={width}
    height={height}
    className={className}
  >
    <g strokeLinecap="round" strokeLinejoin="round">
      {/* EXPLORE - Top */}
      <g>
        <circle cx="200" cy="80" r="45" stroke="#22d3ee" strokeWidth="2.5" fill="none"/>
        <circle cx="195" cy="75" r="15" stroke="#e5e7eb" strokeWidth="2"/>
        <line x1="206" y1="86" x2="218" y2="98" stroke="#e5e7eb" strokeWidth="3"/>
        <text x="200" y="115" textAnchor="middle" fill="#e5e7eb" fontSize="11" fontFamily="system-ui">EXPLORE</text>
      </g>
      
      {/* Arrow: EXPLORE → BACKTEST */}
      <path d="M240 100 Q280 120 290 160" stroke="#94a3b8" strokeWidth="2" fill="none"/>
      <polygon points="295,165 285,160 290,150" fill="#94a3b8"/>
      
      {/* BACKTEST - Right */}
      <g>
        <circle cx="320" cy="200" r="45" stroke="#22d3ee" strokeWidth="2.5" fill="none"/>
        <circle cx="320" cy="195" r="16" stroke="#e5e7eb" strokeWidth="2"/>
        <line x1="320" y1="195" x2="320" y2="185" stroke="#e5e7eb" strokeWidth="2"/>
        <line x1="320" y1="195" x2="328" y2="200" stroke="#e5e7eb" strokeWidth="2"/>
        <path d="M308 205 L302 195 L308 185" stroke="#e5e7eb" strokeWidth="1.5" fill="none"/>
        <text x="320" y="235" textAnchor="middle" fill="#e5e7eb" fontSize="11" fontFamily="system-ui">BACKTEST</text>
      </g>
      
      {/* Arrow: BACKTEST → VALIDATE */}
      <path d="M290 245 Q270 290 230 310" stroke="#94a3b8" strokeWidth="2" fill="none"/>
      <polygon points="225,315 235,310 230,300" fill="#94a3b8"/>
      
      {/* VALIDATE - Bottom */}
      <g>
        <circle cx="200" cy="320" r="45" stroke="#22d3ee" strokeWidth="2.5" fill="none"/>
        <path d="M180 315 L195 330 L220 300" stroke="#e5e7eb" strokeWidth="3" fill="none"/>
        <text x="200" y="355" textAnchor="middle" fill="#e5e7eb" fontSize="11" fontFamily="system-ui">VALIDATE</text>
      </g>
      
      {/* Arrow: VALIDATE → LEARN */}
      <path d="M160 300 Q120 280 105 245" stroke="#94a3b8" strokeWidth="2" fill="none"/>
      <polygon points="100,240 110,245 115,235" fill="#94a3b8"/>
      
      {/* LEARN - Left */}
      <g>
        <circle cx="80" cy="200" r="45" stroke="#22d3ee" strokeWidth="2.5" fill="none"/>
        <path d="M70 185 Q80 175 90 185 Q100 175 95 190 Q100 200 90 205 Q95 215 80 215 Q65 215 70 205 Q60 200 65 190 Q60 175 70 185" stroke="#e5e7eb" strokeWidth="2" fill="none"/>
        <line x1="65" y1="178" x2="60" y2="170" stroke="#22d3ee" strokeWidth="1.5"/>
        <line x1="95" y1="178" x2="100" y2="170" stroke="#22d3ee" strokeWidth="1.5"/>
        <text x="80" y="235" textAnchor="middle" fill="#e5e7eb" fontSize="11" fontFamily="system-ui">LEARN</text>
      </g>
      
      {/* Arrow: LEARN → EXPLORE */}
      <path d="M110 155 Q130 120 160 100" stroke="#94a3b8" strokeWidth="2" fill="none"/>
      <polygon points="165,95 155,100 160,110" fill="#94a3b8"/>
      
      {/* Center: Ralph paw print */}
      <g stroke="#22d3ee" strokeWidth="1.5" fill="#22d3ee" opacity="0.6">
        <ellipse cx="200" cy="190" rx="12" ry="15"/>
        <circle cx="182" cy="175" r="6"/>
        <circle cx="218" cy="175" r="6"/>
        <circle cx="175" cy="190" r="5"/>
        <circle cx="225" cy="190" r="5"/>
      </g>
      
      {/* Small sparkles */}
      <g stroke="#22d3ee" strokeWidth="1">
        <path d="M250 80 L250 70 M245 75 L255 75"/>
        <path d="M355 200 L355 190 M350 195 L360 195"/>
        <path d="M250 330 L250 340 M245 335 L255 335"/>
        <path d="M45 200 L45 190 M40 195 L50 195"/>
      </g>
    </g>
  </svg>
);

/**
 * Apex Phases Visualization
 * Shows the journey from Phase 1 (Sprint) → Phase 2 (PA Builder) → Phase 3 (Income)
 */
export const ApexPhases: React.FC<IllustrationProps> = ({ 
  className, 
  width = 700, 
  height = 200 
}) => (
  <svg 
    xmlns="http://www.w3.org/2000/svg" 
    viewBox="0 0 700 200" 
    fill="none"
    width={width}
    height={height}
    className={className}
  >
    <defs>
      <linearGradient id="pathGrad" x1="0%" y1="0%" x2="100%" y2="0%">
        <stop offset="0%" stopColor="#22c55e"/>
        <stop offset="50%" stopColor="#eab308"/>
        <stop offset="100%" stopColor="#ef4444"/>
      </linearGradient>
    </defs>
    
    <g strokeLinecap="round" strokeLinejoin="round">
      {/* The journey path */}
      <path 
        d="M80 140 Q150 140 200 130 Q300 110 350 100 Q450 85 500 70 Q580 50 620 60" 
        stroke="url(#pathGrad)" 
        strokeWidth="4" 
        fill="none" 
        strokeDasharray="8,4"
      />
      
      {/* Phase 1: Sprint - Green */}
      <g>
        <circle cx="100" cy="100" r="50" stroke="#22c55e" strokeWidth="2.5" fill="none"/>
        <circle cx="95" cy="75" r="8" stroke="#e5e7eb" strokeWidth="2"/>
        <path d="M95 83 L95 100 M95 90 L80 85 M95 90 L110 95" stroke="#e5e7eb" strokeWidth="2"/>
        <path d="M95 100 L80 120 M95 100 L110 115" stroke="#e5e7eb" strokeWidth="2"/>
        <line x1="60" y1="95" x2="70" y2="95" stroke="#22c55e" strokeWidth="1.5"/>
        <line x1="58" y1="100" x2="68" y2="100" stroke="#22c55e" strokeWidth="1.5"/>
        <line x1="60" y1="105" x2="70" y2="105" stroke="#22c55e" strokeWidth="1.5"/>
        <text x="100" y="165" textAnchor="middle" fill="#22c55e" fontSize="14" fontWeight="bold" fontFamily="system-ui">PHASE 1</text>
        <text x="100" y="182" textAnchor="middle" fill="#e5e7eb" fontSize="11" fontFamily="system-ui">Sprint</text>
      </g>
      
      {/* Phase 2: PA Builder - Yellow */}
      <g>
        <circle cx="350" cy="80" r="50" stroke="#eab308" strokeWidth="2.5" fill="none"/>
        <rect x="330" y="60" width="40" height="35" stroke="#e5e7eb" strokeWidth="2" fill="none"/>
        <line x1="330" y1="70" x2="370" y2="70" stroke="#e5e7eb" strokeWidth="1.5"/>
        <line x1="330" y1="80" x2="370" y2="80" stroke="#e5e7eb" strokeWidth="1.5"/>
        <line x1="355" y1="45" x2="355" y2="60" stroke="#eab308" strokeWidth="2"/>
        <line x1="355" y1="45" x2="375" y2="45" stroke="#eab308" strokeWidth="2"/>
        <line x1="375" y1="45" x2="375" y2="55" stroke="#eab308" strokeWidth="1.5"/>
        <text x="350" y="145" textAnchor="middle" fill="#eab308" fontSize="14" fontWeight="bold" fontFamily="system-ui">PHASE 2</text>
        <text x="350" y="162" textAnchor="middle" fill="#e5e7eb" fontSize="11" fontFamily="system-ui">PA Builder</text>
      </g>
      
      {/* Phase 3: Income - Red */}
      <g>
        <circle cx="600" cy="60" r="50" stroke="#ef4444" strokeWidth="2.5" fill="none"/>
        <path d="M560 85 L580 50 L590 65 L610 35 L640 85" stroke="#e5e7eb" strokeWidth="2.5" fill="none"/>
        <line x1="610" y1="35" x2="610" y2="20" stroke="#ef4444" strokeWidth="2"/>
        <path d="M610 20 L625 27 L610 34" fill="#ef4444"/>
        <text x="600" y="125" textAnchor="middle" fill="#ef4444" fontSize="14" fontWeight="bold" fontFamily="system-ui">PHASE 3</text>
        <text x="600" y="142" textAnchor="middle" fill="#e5e7eb" fontSize="11" fontFamily="system-ui">Income</text>
      </g>
      
      {/* Difficulty stars */}
      <polygon points="100,135 103,141 110,141 105,145 107,152 100,148 93,152 95,145 90,141 97,141" fill="#22c55e"/>
      <polygon points="340,110 343,116 350,116 345,120 347,127 340,123 333,127 335,120 330,116 337,116" fill="#eab308"/>
      <polygon points="360,110 363,116 370,116 365,120 367,127 360,123 353,127 355,120 350,116 357,116" fill="#eab308"/>
      <polygon points="580,90 583,96 590,96 585,100 587,107 580,103 573,107 575,100 570,96 577,96" fill="#ef4444"/>
      <polygon points="600,90 603,96 610,96 605,100 607,107 600,103 593,107 595,100 590,96 597,96" fill="#ef4444"/>
      <polygon points="620,90 623,96 630,96 625,100 627,107 620,103 613,107 615,100 610,96 617,96" fill="#ef4444"/>
    </g>
  </svg>
);

export default { RalphHero, DiscoveryLoop, ApexPhases };
