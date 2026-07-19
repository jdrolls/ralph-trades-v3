import Link from 'next/link';

export default function Footer() {
  return (
    <footer className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 pb-6 text-sm text-ralph-muted">
      <Link href="/about" className="hover:text-ralph-accent transition-colors">About Ralph</Link>
    </footer>
  );
}
