import { LoaderCircle } from 'lucide-react';

// Marks a control whose command is saved but not yet reflected in the published view.
export function Spinner({ size = 15 }: { size?: number }) {
  return <LoaderCircle size={size} className="button-spinner" aria-hidden="true" />;
}
