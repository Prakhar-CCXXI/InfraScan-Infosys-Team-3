import { ShieldCheck, AlertTriangle, Activity, TrendingUp, Layers, Download } from 'lucide-react';
import { Card, Badge } from './ui.jsx';
import { mediaUrl } from '../services/api.js';

const PRIORITY_STYLE = {
  URGENT_REVIEW: 'bg-rose-100 text-rose-800 border-rose-200',
  PRIORITY_MAINTENANCE: 'bg-amber-100 text-amber-800 border-amber-200',
  SCHEDULED_MAINTENANCE: 'bg-sky-100 text-sky-800 border-sky-200',
  ROUTINE_MONITORING: 'bg-emerald-100 text-emerald-800 border-emerald-200',
  NO_ACTION: 'bg-slate-100 text-slate-700 border-slate-200',
};

export default function MlInsightsPanel({ data, onZoom }) {
  const report = data?.engineering_report;
  const unc = data?.uncertainty;
  const prog = data?.progression;
  const changeImg = data?.visuals?.change ? mediaUrl(data.visuals.change) : null;

  if (!report && !unc && !prog) return null;

  const band = unc?.severity_band;
  const ch = prog?.change;
  const fc = prog?.forecast;
  const highUnc =
    report?.uncertainty_flag?.field_verification_required ||
    (unc?.calibrated && unc?.tau != null && unc?.image_uncertainty >= unc.tau);

  return (
    <div className="space-y-4">
      {/* 1. Deterministic Standards Rule Engine */}
      {report && (
        <div>
          <Card title="Verified Engineering Report (Standards Rule Engine)">
            <div className="space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge cls={PRIORITY_STYLE[report.priority] || PRIORITY_STYLE.NO_ACTION}>
                    {(report.priority || 'REVIEW').replace(/_/g, ' ')}
                  </Badge>
                  {report.scale_status && (
                    <span className="rounded-md bg-slate-100 px-2 py-0.5 text-[11px] font-medium text-slate-600">
                      Scale: {report.scale_status.replace(/_/g, ' ')}
                    </span>
                  )}
                </div>
                {report.verification?.ok && (
                  <span className="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2.5 py-0.5 text-[11px] font-medium text-emerald-700 border border-emerald-200">
                    <ShieldCheck className="h-3.5 w-3.5" />
                    Verified ({report.verification.n_numbers_checked} nums · {report.verification.n_citations_checked} cites)
                  </span>
                )}
              </div>

              <p className="text-sm font-medium text-slate-900">{report.recommended_action}</p>

              {Array.isArray(report.matched_rules) && report.matched_rules.length > 0 && (
                <div className="flex flex-wrap gap-1.5 pt-1">
                  {report.matched_rules.map((r, idx) => (
                    <span
                      key={`${r.rule_id}-${idx}`}
                      className="rounded border border-slate-200 bg-slate-50 px-2 py-0.5 font-mono text-[11px] text-slate-700"
                      title={`${r.rule_id} (${r.clause_status || 'rule'})`}
                    >
                      {r.citation_id}
                    </span>
                  ))}
                </div>
              )}

              {data?.image_quality && (
                <div className="flex flex-wrap items-center gap-2 text-[11px] text-slate-600">
                  <span
                    className={`rounded-full px-2 py-0.5 font-medium ${
                      data.image_quality.quality_grade === 'good'
                        ? 'bg-emerald-50 text-emerald-700 border border-emerald-200'
                        : 'bg-amber-50 text-amber-800 border border-amber-200'
                    }`}
                  >
                    Image Quality: {data.image_quality.quality_grade}
                  </span>
                  <span>Blur: {data.image_quality.blur_score}</span>
                  <span>?</span>
                  <span>Brightness: {data.image_quality.brightness}</span>
                </div>
              )}

              {data?.predictionId && (
                <div className="flex flex-wrap items-center gap-1.5 border-t border-slate-100 pt-2.5">
                  <span className="mr-1 inline-flex items-center gap-1 text-xs font-medium text-slate-500">
                    <Download className="h-3.5 w-3.5" />
                    Export:
                  </span>
                  {[
                    { fmt: 'pdf', label: 'PDF' },
                    { fmt: 'csv', label: 'CSV' },
                    { fmt: 'xlsx', label: 'Excel' },
                    { fmt: 'json', label: 'JSON' },
                  ].map(({ fmt, label }) => (
                    <a
                      key={fmt}
                      href={mediaUrl(`/api/v1/reports/${data.predictionId}/export?format=${fmt}`)}
                      target="_blank"
                      rel="noreferrer"
                      className="rounded-md border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
                    >
                      {label}
                    </a>
                  ))}
                </div>
              )}

              {report.disclaimer && (
                <p className="border-t border-slate-100 pt-2 text-[11px] text-slate-500">
                  {report.disclaimer}
                </p>
              )}
            </div>
          </Card>
        </div>
      )}

      {/* 2. Option B: Uncertainty & Selective Flip-TTA */}
      {unc && (
        <div>
          <Card title="Model Uncertainty & Calibration">
            <div className="space-y-3">
              {highUnc && (
                <div className="flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 p-2.5 text-xs text-amber-900">
                  <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
                  <span>
                    <strong>High uncertainty detected.</strong> Field verification by a qualified engineer is recommended before acting.
                  </span>
                </div>
              )}

              <div className="grid grid-cols-2 gap-2 text-xs">
                <div className="rounded-lg border border-slate-100 bg-slate-50 p-2.5">
                  <div className="text-slate-500">Crack Confidence</div>
                  <div className="mt-0.5 text-sm font-semibold text-slate-900">
                    {unc.image_crack_confidence != null
                      ? `${(unc.image_crack_confidence * 100).toFixed(1)}%`
                      : '—'}
                  </div>
                </div>
                <div className="rounded-lg border border-slate-100 bg-slate-50 p-2.5">
                  <div className="text-slate-500">Image Uncertainty</div>
                  <div className="mt-0.5 text-sm font-semibold text-slate-900">
                    {unc.image_uncertainty != null ? Number(unc.image_uncertainty).toFixed(3) : '—'}
                    {unc.tau != null && (
                      <span className="ml-1 text-[11px] font-normal text-slate-500">
                        (τ={Number(unc.tau).toFixed(2)})
                      </span>
                    )}
                  </div>
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-2 text-xs">
                <span
                  className={`inline-flex items-center gap-1 rounded-full px-2.5 py-0.5 font-medium ${
                    unc.tta_escalated
                      ? 'bg-indigo-50 text-indigo-700 border border-indigo-200'
                      : 'bg-slate-100 text-slate-600'
                  }`}
                >
                  <Layers className="h-3.5 w-3.5" />
                  {unc.tta_escalated
                    ? `Selective Flip-TTA Escalated (+${Math.round(unc.tta_extra_ms || 0)} ms)`
                    : 'Base Pass (TTA Not Needed)'}
                </span>
                {unc.calibrated && (
                  <span className="rounded-full bg-emerald-50 px-2 py-0.5 text-[11px] font-medium text-emerald-700">
                    T-Calibrated
                  </span>
                )}
              </div>

              {band && band.lower != null && band.upper != null && (
                <div className="rounded-lg border border-slate-100 bg-slate-50 px-3 py-2 text-xs text-slate-700">
                  <span className="text-slate-500">Severity Plausible Band: </span>
                  <span className="font-semibold text-slate-900">
                    {Number(band.lower).toFixed(1)} – {Number(band.upper).toFixed(1)}
                  </span>
                  <span className="ml-1 text-slate-500">/ 100</span>
                </div>
              )}
            </div>
          </Card>
        </div>
      )}

      {/* 3. Option A: Multi-Visit Progression & Change Detection */}
      {prog && (
        <div>
          <Card title="Multi-Visit Crack Progression & Forecast">
            <div className="grid items-start gap-4 md:grid-cols-12">
              <div className={`space-y-3 ${changeImg ? 'md:col-span-7' : 'md:col-span-12'}`}>
                <div className="flex flex-wrap items-center gap-2">
                  <span className="inline-flex items-center gap-1 rounded-md bg-slate-100 px-2.5 py-1 text-xs font-medium text-slate-700">
                    <Activity className="h-3.5 w-3.5" />
                    Status: {(ch?.status || 'unavailable').replace(/_/g, ' ')}
                  </span>
                  {(ch?.active_growth || ch?.widening) && (
                    <span className="inline-flex items-center gap-1 rounded-md bg-rose-50 px-2.5 py-1 text-xs font-medium text-rose-700 border border-rose-200">
                      <TrendingUp className="h-3.5 w-3.5" />
                      Active Progression Detected
                    </span>
                  )}
                </div>

                {ch?.status === 'ok' && (
                  <div className="grid grid-cols-2 gap-2 text-xs sm:grid-cols-3">
                    <div className="rounded-lg border border-slate-100 bg-slate-50 p-2.5">
                      <div className="text-slate-500">New Crack Length</div>
                      <div className="mt-0.5 text-sm font-semibold text-slate-900">
                        {ch.new_length_px != null ? `+${Number(ch.new_length_px).toFixed(1)} px` : '0 px'}
                      </div>
                    </div>
                    <div className="rounded-lg border border-slate-100 bg-slate-50 p-2.5">
                      <div className="text-slate-500">Max Width Delta</div>
                      <div className="mt-0.5 text-sm font-semibold text-slate-900">
                        {ch.delta_max_width_mm != null
                          ? `${Number(ch.delta_max_width_mm) >= 0 ? '+' : ''}${Number(ch.delta_max_width_mm).toFixed(3)} mm`
                          : ch.delta_max_width_px != null
                          ? `${Number(ch.delta_max_width_px) >= 0 ? '+' : ''}${Number(ch.delta_max_width_px).toFixed(2)} px`
                          : '—'}
                      </div>
                    </div>
                    <div className="rounded-lg border border-slate-100 bg-slate-50 p-2.5">
                      <div className="text-slate-500">Forecast</div>
                      <div className="mt-0.5 text-sm font-semibold text-slate-900">
                        {fc?.expected_date || (fc?.status ? fc.status.replace(/_/g, ' ') : 'Need ≥2 visits')}
                      </div>
                    </div>
                  </div>
                )}

                {fc?.status === 'threshold_exceeded' && (
                  <p className="text-xs font-medium text-rose-700">
                    Critical severity/width threshold already exceeded on this inspection.
                  </p>
                )}
              </div>

              {changeImg && (
                <div className="md:col-span-5">
                  <div
                    className="cursor-pointer overflow-hidden rounded-lg border border-slate-200 bg-slate-100 p-1.5"
                    onClick={() => onZoom?.({ src: changeImg, label: 'Visit-to-Visit Change Overlay' })}
                    title="Click to zoom"
                  >
                    <img
                      src={changeImg}
                      alt="Visit-to-visit crack change overlay"
                      className="max-h-48 w-full rounded object-contain"
                    />
                    <div className="mt-1 text-center text-[11px] text-slate-500">
                      Visit-to-Visit Change Overlay (click to zoom)
                    </div>
                  </div>
                </div>
              )}
            </div>
          </Card>
        </div>
      )}
    </div>
  );
}
