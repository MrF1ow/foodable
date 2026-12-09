import type { Notice, NoticeCode, NoticeSubject } from "./notices.js";
import { noticeDismissPair, noticeDismissScope } from "../../copy/notices.js";

export type NoticeSubjectKind = NoticeSubject["kind"];

export type NoticeDismissal = {
    id: string;
    householdId: string;
    code: NoticeCode;
    subjectKind: NoticeSubjectKind;
    subjectId: string;
    relatedKey: string;
    dismissedBy: string | null;
    createdAt: string;
};

export type DismissalKey = {
    code: NoticeCode;
    subjectKind: NoticeSubjectKind;
    subjectId: string;
    relatedKey: string;
};
export function dismissalKeyString(key: DismissalKey): string {
    return `${key.code}|${key.subjectKind}|${key.subjectId}|${key.relatedKey}`;
}

/** Order pair subjects so subject_id is the smaller uuid and related_key the larger. */
export function normalizePairIds(
    idA: string,
    idB: string,
): {
    subjectId: string;
    relatedKey: string;
} {
    if (idA === idB) {
        return { subjectId: idA, relatedKey: "" };
    }
    if (idA < idB) return { subjectId: idA, relatedKey: idB };
    return { subjectId: idB, relatedKey: idA };
}

export function dismissalKey(notice: Notice): DismissalKey {
    const subject = notice.subject;
    if (noticeDismissPair(notice.code)) {
        const foodRel = notice.related.find((r) => r.kind === "food");
        if (foodRel) {
            const pair = normalizePairIds(subject.id, foodRel.id);
            return {
                code: notice.code,
                subjectKind: subject.kind,
                subjectId: pair.subjectId,
                relatedKey: pair.relatedKey,
            };
        }
    }
    return {
        code: notice.code,
        subjectKind: subject.kind,
        subjectId: subject.id,
        // Empty unless the notice ties its dismissal to something that changes.
        relatedKey: noticeDismissScope(notice),
    };
}

export function lookupDismissalKey(
    code: NoticeCode,
    subjectKind: NoticeSubjectKind,
    subjectId: string,
    relatedId?: string,
): DismissalKey {
    if (noticeDismissPair(code) && relatedId) {
        const pair = normalizePairIds(subjectId, relatedId);
        return {
            code,
            subjectKind,
            subjectId: pair.subjectId,
            relatedKey: pair.relatedKey,
        };
    }
    return { code, subjectKind, subjectId, relatedKey: relatedId ?? "" };
}

export function isDismissedIn(
    notice: Notice,
    dismissed: ReadonlySet<string>,
): boolean {
    const key = dismissalKey(notice);
    if (dismissed.has(dismissalKeyString(key))) return true;
    if (noticeDismissPair(notice.code)) {
        const alt = lookupDismissalKey(
            notice.code,
            notice.subject.kind,
            notice.subject.id,
            notice.related.find((r) => r.kind === "food")?.id,
        );
        return dismissed.has(dismissalKeyString(alt));
    }
    return false;
}
