/** 操作名的中文映射：后端枚举不再直接露到界面上。 */
export const OP_CN: Record<string, string> = {
  import: '导入', upload: '入库', archive: '归档', rename: '重命名', move: '移动', relocate: '重新关联',
  delete: '删除(回收站)', restore: '恢复', purge: '彻底删除', undo: '撤销',
  approve: '审核确认', review: '人工审核', fix: '修正', patch: '修正',
  bundle_create: '新建业务包', bundle_delete: '解散业务包', bundle_merge: '合并业务包',
  bundle_rebuild: '重建归集', bundle_requirements: '调整必备单据清单',
  duplicate_primary: '选择主件并保留副本', duplicate_restore: '撤回重复件或版本处理',
}

export function opText(op?: string | null): string {
  return (op && OP_CN[op]) || op || ''
}

/** 字段取值来源：让用户一眼分清「机器猜的」和「自己填的」。 */
export const FIELD_SOURCE_CN: Record<string, string> = {
  rule: '规则', ai: 'AI', manual: '人工', sample: '样例', ledger: '台账', kie: '视觉KIE',
}

export function fieldSourceText(source?: string | null): string {
  return (source && FIELD_SOURCE_CN[source]) || source || ''
}
