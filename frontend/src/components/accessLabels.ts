// 접근 탭과 신청 화면이 함께 쓰는 표기
export const TYPE: Record<string, string> = { user: '사용자', group: '그룹', authority: '권한 조건', agent: 'Agent', app: '앱' };
export const ROLE: Record<string, string> = { reader: '읽기', editor: '편집', owner: '담당자' };

export const errorText = (e: any): string => {
    const d = e?.response?.data?.detail;
    return typeof d === 'string' ? d : d?.message || '요청을 처리하지 못했습니다.';
};
