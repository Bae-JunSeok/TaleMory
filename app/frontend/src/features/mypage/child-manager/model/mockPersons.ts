/**
 * 마이페이지 주인공/동행자 섹션 목업 데이터.
 * 실제 API 연동 전 화면 레이아웃/인터랙션 확인용.
 * TODO: API 연동 후 삭제하고 usePersons 훅으로 대체.
 */

import type { Person } from '../../../../entities/person'

export const mockPersons: Person[] = [
  { id: '101', userId: 1, name: '김별', nameKo: '김별', nameEn: 'Byeol', age: 6, gender: 'female', role: 'child' },
  { id: '102', userId: 1, name: '김달', nameKo: '김달', nameEn: 'Dal', age: 3, gender: 'male', role: 'child' },
  { id: '201', userId: 1, name: '엄마', age: 37, gender: 'female', role: 'companion' },
  { id: '202', userId: 1, name: '아빠', age: 39, gender: 'male', role: 'companion' },
]
