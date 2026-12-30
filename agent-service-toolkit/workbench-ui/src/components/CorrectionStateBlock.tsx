import type {
  AppliedCorrection,
  ChangeReport,
  ChangeReview,
  FactVersion,
  ReviewReopen,
  Role,
} from '../types';

export interface CorrectionActionTarget {
  employeeId: number;
  reportId: number;
  fieldName: string;
  oldValue: string;
}

export function CorrectionStateBlock({
  report,
  review,
  versions,
  relations,
  reopened,
  role,
  employeeId,
  onFocusReport,
  onRenewCorrection,
  onNewAppliedCorrection,
  onApplyChangeReport,
}: {
  report: ChangeReport;
  review?: ChangeReview;
  versions: FactVersion[] | null;
  relations: AppliedCorrection[] | null;
  reopened?: ReviewReopen;
  role: Role;
  employeeId: number;
  onFocusReport: (reportId: number) => void;
  onRenewCorrection: (target: CorrectionActionTarget) => void;
  onNewAppliedCorrection: (target: CorrectionActionTarget) => void;
  onApplyChangeReport: (target: CorrectionActionTarget) => void;
}) {
  const incoming = relations?.find((x) => x.correctiveReportId === report.id);
  const outgoing = relations?.find((x) => x.parentReportId === report.id);
  const applied = versions?.find((x) => x.sourceReportId === report.id);
  const target: CorrectionActionTarget = {
    employeeId,
    reportId: report.id,
    fieldName: report.fieldName,
    oldValue: report.reportedValue,
  };
  const canEdit = role === 'ADMIN' || role === 'HR';

  return (
    <>
      {incoming ? (
        <p>
          执行后纠错申请：来源申报 #{Number(incoming.parentReportId)}，基准事实版本编号{' '}
          {Number(incoming.baseVersionId)}{' '}
          <button
            type="button"
            className="text"
            data-action="focus-change-report"
            data-report-id={Number(incoming.parentReportId)}
            onClick={() => onFocusReport(Number(incoming.parentReportId))}
          >
            查看申报 #{Number(incoming.parentReportId)}
          </button>
        </p>
      ) : null}

      {outgoing ? (
        <p>
          关联纠错申报 #{Number(outgoing.correctiveReportId)}{' '}
          <button
            type="button"
            className="text"
            data-action="focus-change-report"
            data-report-id={Number(outgoing.correctiveReportId)}
            onClick={() => onFocusReport(Number(outgoing.correctiveReportId))}
          >
            查看申报 #{Number(outgoing.correctiveReportId)}
          </button>
        </p>
      ) : null}

      {incoming && !applied && outgoing ? (
        <p className="notice">已转后续申请，旧申请不可执行，历史结论保留。</p>
      ) : null}

      {incoming && !applied && !outgoing && incoming.baseCurrent === false ? (
        <p className="notice warning">基准已过期，不能执行旧申请。请重新核对当前事实后办理。</p>
      ) : null}

      {applied ? (
        <p className="notice success">
          已执行，生成任职版本 {Number(applied.versionNo)}。
          {applied.systemTo ? '该版本已由后续版本替代。' : '该版本仍是此任职的最新记录。'}
        </p>
      ) : null}

      {incoming && !applied && !outgoing ? (
        <p className="notice">
          {incoming.baseCurrent === false
            ? '基准已过期，旧核查结论保留，请重新办理。'
            : review?.decision === 'SUPPORTED'
              ? '已核查支持，执行时仍须核对基准版本。'
              : review
                ? '尚未取得支持结论，请继续核查。'
                : '纠错申请待人工核查，尚未改变事实。'}
        </p>
      ) : null}

      {versions === null || relations === null ? (
        <p className="small">执行与纠错状态暂不可用，请检查服务权限和数据库升级状态。</p>
      ) : canEdit ? (
        <>
          {incoming && !applied && !outgoing && incoming.baseCurrent === false ? (
            <button
              type="button"
              className="text"
              data-action="renew-correction"
              data-employee-id={target.employeeId}
              data-report-id={target.reportId}
              data-field-name={target.fieldName}
              data-old-value={target.oldValue}
              onClick={() => onRenewCorrection(target)}
            >
              重新核对并办理
            </button>
          ) : null}
          {applied && !applied.systemTo && !outgoing && !reopened ? (
            <button
              type="button"
              className="text"
              data-action="new-applied-correction"
              data-employee-id={target.employeeId}
              data-report-id={target.reportId}
              data-field-name={target.fieldName}
              data-old-value={target.oldValue}
              onClick={() => onNewAppliedCorrection(target)}
            >
              提出执行后纠错
            </button>
          ) : null}
          {!applied &&
          review?.decision === 'SUPPORTED' &&
          !reopened &&
          !outgoing &&
          (!incoming || incoming.baseCurrent === true) ? (
            <button
              type="button"
              className="text"
              data-action="apply-change-report"
              data-employee-id={target.employeeId}
              data-report-id={target.reportId}
              data-field-name={target.fieldName}
              data-old-value={target.oldValue}
              onClick={() => onApplyChangeReport(target)}
            >
              核对并执行更正
            </button>
          ) : null}
        </>
      ) : null}
    </>
  );
}
