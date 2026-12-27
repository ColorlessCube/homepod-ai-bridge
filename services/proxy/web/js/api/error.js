export class ApiError extends Error {
  // status 为 0 表示没有连上服务
  constructor(status, message) { super(message); this.status = status; }
}
