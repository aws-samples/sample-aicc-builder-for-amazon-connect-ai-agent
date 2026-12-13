/**
 * Shows the Terraform / CDK project derived from the session's CloudFormation
 * template (the Infrastructure tab). The conversion runs as a background job on
 * the backend; this panel starts it, polls it and lists the resulting files.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { Loader2, Copy, Check, AlertTriangle, RefreshCw } from 'lucide-react';
import { useBuilderStore } from '../stores/builderStore';
import { useSessionStore } from '../stores/sessionStore';
import { ensureIacConversion, type IacStatus } from '../services/workspaceApi';
import { IAC_FORMAT_LABELS } from './IacFormatSelector';
import { cn } from '../lib/utils';

export function IacConvertedPanel({ ready }: { ready: boolean }) {
  const iacFormat = useBuilderStore((s) => s.iacFormat);
  const { currentSessionId } = useSessionStore();
  const [status, setStatus] = useState<IacStatus | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const run = useRef(0);

  const start = useCallback(async () => {
    if (!currentSessionId || iacFormat === 'cloudformation' || !ready) return;
    const id = ++run.current;
    setStatus({ ok: true, status: 'running', warnings: [], files: [] });
    const result = await ensureIacConversion(currentSessionId, iacFormat, (s) => {
      if (id === run.current) setStatus(s);
    });
    if (id === run.current) {
      setStatus(result);
      setSelected((cur) => (cur && result.files.some((f) => f.path === cur) ? cur : result.files[0]?.path ?? null));
    }
  }, [currentSessionId, iacFormat, ready]);

  useEffect(() => {
    setStatus(null);
    setSelected(null);
    void start();
    return () => {
      run.current += 1;
    };
  }, [start]);

  if (iacFormat === 'cloudformation') return null;
  const label = IAC_FORMAT_LABELS[iacFormat].label;
  const file = status?.files.find((f) => f.path === selected) ?? null;

  return (
    <div className="mt-4 rounded-lg border border-surface-200 dark:border-surface-700 overflow-hidden">
      <div className="flex items-center justify-between gap-2 px-3 py-2 bg-surface-50 dark:bg-surface-800 text-sm">
        <span className="font-medium text-surface-700 dark:text-surface-200">{label} (generated from the template above)</span>
        <button
          type="button"
          onClick={() => void start()}
          title="Convert again"
          aria-label="Convert again"
          className="p-1 rounded hover:bg-surface-200 dark:hover:bg-surface-700 text-surface-500"
        >
          <RefreshCw className="w-4 h-4" />
        </button>
      </div>

      {(!status || status.status === 'running' || status.status === 'none') && (
        <div className="flex items-center gap-2 px-3 py-4 text-sm text-surface-500">
          <Loader2 className="w-4 h-4 animate-spin" />
          {ready ? `Converting the infrastructure to ${label}… this takes a few minutes.` : 'Waiting for the infrastructure template.'}
        </div>
      )}

      {status && ['failed', 'error', 'no_template'].includes(status.status) && (
        <div className="flex items-start gap-2 px-3 py-3 text-sm text-red-600 dark:text-red-400">
          <AlertTriangle className="w-4 h-4 mt-0.5 shrink-0" />
          <span>{status.error || 'The conversion did not finish.'}</span>
        </div>
      )}

      {status?.status === 'ready' && (
        <>
          {status.mode === 'fallback' && (
            <div className="flex items-start gap-2 px-3 py-2 text-xs bg-amber-50 dark:bg-amber-900/20 text-amber-800 dark:text-amber-300">
              <AlertTriangle className="w-4 h-4 mt-0.5 shrink-0" />
              <span>
                The converted resources could not be verified, so this project wraps the validated CloudFormation template
                ({iacFormat === 'terraform' ? 'aws_cloudformation_stack' : 'CfnInclude'}). It deploys the same stack.
              </span>
            </div>
          )}
          <div className="flex flex-wrap gap-1 px-3 py-2 border-b border-surface-200 dark:border-surface-700">
            {status.files.map((f) => (
              <button
                key={f.path}
                type="button"
                onClick={() => setSelected(f.path)}
                className={cn(
                  'px-2 py-0.5 rounded text-xs font-mono',
                  f.path === selected
                    ? 'bg-primary-600 text-white'
                    : 'bg-surface-100 dark:bg-surface-800 text-surface-600 dark:text-surface-300 hover:bg-surface-200 dark:hover:bg-surface-700'
                )}
              >
                {f.path}
              </button>
            ))}
          </div>
          {file && (
            <div className="relative">
              <button
                type="button"
                onClick={() => {
                  void navigator.clipboard?.writeText(file.content);
                  setCopied(true);
                  setTimeout(() => setCopied(false), 1500);
                }}
                aria-label="Copy file"
                className="absolute top-2 right-2 p-1.5 rounded bg-black/40 text-white hover:bg-black/60"
              >
                {copied ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
              </button>
              <pre className="p-3 text-xs font-mono overflow-auto max-h-[28rem] bg-black/85 text-gray-100 whitespace-pre">{file.content}</pre>
            </div>
          )}
          <p className="px-3 py-2 text-[11px] text-surface-500">
            Included in “Download all” under <code>{iacFormat}/</code>. The CloudFormation template stays in the bundle; deploy.sh uses it.
          </p>
        </>
      )}
    </div>
  );
}
