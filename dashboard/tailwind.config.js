/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    './src/pages/**/*.{js,ts,jsx,tsx,mdx}',
    './src/components/**/*.{js,ts,jsx,tsx,mdx}',
    './src/app/**/*.{js,ts,jsx,tsx,mdx}',
  ],
  theme: {
    extend: {
      colors: {
        'ralph': {
          'bg': '#0a0a0a',
          'card': '#141414',
          'border': '#262626',
          'text': '#e5e5e5',
          'muted': '#737373',
          'accent': '#3b82f6',
          'success': '#10b981',
          'warning': '#f59e0b',
          'error': '#ef4444',
        }
      }
    },
  },
  plugins: [],
}
