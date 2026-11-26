## 改动

卡片头部和内容区原先混用 24/16/12/8px inset，导致同屏标题与正文不齐。现在以 ui/card 为唯一实现，移除 market/dashboard-card，把 10 个行情卡片和全仓调用点迁移到纯标题、标题与动作、标题与说明三种头部；统一 16px 水平 inset、8px 标题下间距，贴边表格使用内部负 margin。

保留行情卡片原有响应式高度和内部滚动，SectorsPage 详情标题也拆入共享头部。增加独立 lint:card-spacing 命令，S8 再接入正式 CI。

## 验证

- npm run typecheck：exit 0
- npm run lint：exit 0
- npm run build：exit 0（保留 chunk >500kB 提示）
- npm test：exit 0，205 pass / 0 fail / 0 skipped
- npm run lint:card-spacing：exit 0，291 处 / 0 违规
- 扫描器反例：4 条违规、exit 1，文件与行号正确
- MarketPage、SectorsPage、AdminDashboardPage：375/1440 实际浏览器截图和 computed-style 检查通过；后台使用真实页面组件的只读 fixture，没有验证登录壳

完整规则、理由、门禁原始输出、八张截图、复现脚本及风险见 frontend/reports/frontend-s3/REPORT.md。仅改 frontend/，未引入依赖、未修改现有测试。
