/**
 * IaC Format Selector
 *
 * Compact dropdown for choosing the infrastructure-code format delivered in the
 * bundle: CloudFormation (default), Terraform (aws + awscc providers) or AWS CDK
 * (TypeScript). Persisted by the builder store (localStorage), like the model.
 */

import { useEffect, useRef, useState } from 'react';
import { Layers, ChevronDown, Check } from 'lucide-react';
import { useBuilderStore } from '../stores/builderStore';
import type { IacFormat, Language } from '../types';
import { IAC_FORMATS } from '../types';
import { cn } from '../lib/utils';

interface IacFormatSelectorProps {
  language: Language;
  variant?: 'header' | 'composer';
  className?: string;
}

export const IAC_FORMAT_LABELS: Record<IacFormat, { label: string; hint: string }> = {
  cloudformation: { label: 'CloudFormation', hint: 'YAML template (default, used by deploy.sh)' },
  terraform: { label: 'Terraform', hint: 'HCL, aws + awscc providers' },
  cdk: { label: 'AWS CDK', hint: 'TypeScript project' },
};

const STRINGS: Record<Language, { label: string; aria: string }> = {
  'en-US': { label: 'Infrastructure as code', aria: 'Select infrastructure-as-code format' },
  'ko-KR': { label: 'IaC 형식', aria: 'IaC 형식 선택' },
  'ja-JP': { label: 'IaC 形式', aria: 'IaC 形式を選択' },
};

export function IacFormatSelector({ language, variant = 'header', className }: IacFormatSelectorProps) {
  const iacFormat = useBuilderStore((s) => s.iacFormat);
  const setIacFormat = useBuilderStore((s) => s.setIacFormat);
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  const t = STRINGS[language] || STRINGS['en-US'];
  const current = IAC_FORMAT_LABELS[iacFormat];

  useEffect(() => {
    if (!open) return;
    const onClick = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', onClick);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onClick);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  const triggerClasses =
    variant === 'header'
      ? 'bg-surface-800 hover:bg-surface-700 text-surface-300 hover:text-white'
      : cn(
          'border border-surface-300 dark:border-surface-600',
          'bg-white dark:bg-surface-800 text-surface-600 dark:text-surface-300',
          'hover:bg-surface-50 dark:hover:bg-surface-700'
        );

  return (
    <div className={cn('relative', className)} ref={ref}>
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-label={t.aria}
        title={`${t.label}: ${current.label}`}
        className={cn('flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs lg:text-sm transition-colors', triggerClasses)}
      >
        <Layers className="w-4 h-4 text-primary-500 dark:text-primary-400" />
        <span className="font-medium">{current.label}</span>
        <ChevronDown className={cn('w-3.5 h-3.5 transition-transform', open && 'rotate-180')} />
      </button>

      {open && (
        <div
          role="listbox"
          aria-label={t.aria}
          className={cn(
            'absolute right-0 z-50 mt-1 min-w-[15rem] rounded-lg overflow-hidden',
            'border border-surface-200 dark:border-surface-700',
            'bg-white dark:bg-surface-850 shadow-lg'
          )}
        >
          {IAC_FORMATS.map((f) => {
            const active = f === iacFormat;
            return (
              <button
                key={f}
                type="button"
                role="option"
                aria-selected={active}
                onClick={() => {
                  setIacFormat(f);
                  setOpen(false);
                }}
                className={cn(
                  'w-full flex items-center justify-between gap-2 px-3 py-2 text-sm text-left transition-colors',
                  active
                    ? 'bg-primary-50 dark:bg-primary-900/30 text-primary-700 dark:text-primary-300'
                    : 'text-surface-700 dark:text-surface-300 hover:bg-surface-100 dark:hover:bg-surface-800'
                )}
              >
                <span className="flex flex-col">
                  <span className="font-medium">{IAC_FORMAT_LABELS[f].label}</span>
                  <span className="text-[11px] opacity-70">{IAC_FORMAT_LABELS[f].hint}</span>
                </span>
                {active && <Check className="w-4 h-4 shrink-0" />}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}
