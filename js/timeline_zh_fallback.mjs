// ComfyUI caches /i18n until the next process start. Keep labels added after
// that cache was built localized in Chinese until locales/zh/main.json is reloaded.
export const TIMELINE_ZH_FALLBACK = {
  imageBinHint: "拖拽排序 · 双击加入当前分段", imageLibraryCardTitle: "拖拽排序，或拖到分段；双击加入当前分段",
  segmentNoteHint: "从上方独立库拖入，或双击图片加入当前分段；每段 Picture / Audio 都从 1 重新编号",
  dropToImageLibrary: "松开：添加到独立参考图库", dropToSegmentImages: "松开：添加图片到第 {index} 段参考图片",
  imageLibraryOnly: "独立参考图库只能拖入图片文件", segmentImagesOnly: "分段参考图片区只能拖入图片文件",
  imageLibraryAdded: "已添加到独立参考图库：{name}", imageLibraryAddedMany: "已添加 {count} 张图片到独立参考图库",
  segmentImageAdded: "已将「{name}」加入第 {index} 段参考图片", segmentImageExists: "「{name}」已在第 {index} 段参考图片中",
  segmentImagesAdded: "已添加 {count} 张图片到第 {index} 段参考图片", segmentImagesFull: "第 {index} 段参考图片已满（最多 {limit} 张）；新增图片已存入独立参考图库",
  segmentImagesPartial: "已添加 {added} 张到第 {index} 段参考图片；该段已达 {limit} 张上限，其余仅存入独立参考图库",
};
