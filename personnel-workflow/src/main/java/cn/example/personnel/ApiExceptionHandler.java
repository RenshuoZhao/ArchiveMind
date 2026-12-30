package cn.example.personnel;

import org.springframework.dao.DataIntegrityViolationException;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.http.converter.HttpMessageNotReadableException;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.RestControllerAdvice;

@RestControllerAdvice
public class ApiExceptionHandler {
    @ExceptionHandler(org.springframework.dao.PessimisticLockingFailureException.class)
    public ResponseEntity<ApiModels.ErrorResponse> concurrentUpdate(org.springframework.dao.PessimisticLockingFailureException ex) {
        return ResponseEntity.status(HttpStatus.CONFLICT).body(new ApiModels.ErrorResponse(
                "CONCURRENT_UPDATE", "记录正被其他请求处理，请刷新后重试。"));
    }
    @ExceptionHandler(org.springframework.jdbc.BadSqlGrammarException.class)
    public ResponseEntity<ApiModels.ErrorResponse> schema(org.springframework.jdbc.BadSqlGrammarException ex) {
        int code=ex.getSQLException().getErrorCode();
        if (code==1146 || code==1054) return ResponseEntity.status(503).body(new ApiModels.ErrorResponse(
            "SCHEMA_NOT_READY","当前数据库结构尚未完成升级，请管理员运行环境检查，按缺失项升级后重试。"));
        return ResponseEntity.status(500).body(new ApiModels.ErrorResponse("QUERY_FAILED","业务查询未完成，请检查服务端日志。"));
    }
    @ExceptionHandler(BusinessException.class)
    public ResponseEntity<ApiModels.ErrorResponse> business(BusinessException ex) {
        return ResponseEntity.status(ex.status()).body(new ApiModels.ErrorResponse(ex.code(), ex.getMessage()));
    }

    @ExceptionHandler(DataIntegrityViolationException.class)
    public ResponseEntity<ApiModels.ErrorResponse> integrity(DataIntegrityViolationException ex) {
        return ResponseEntity.status(HttpStatus.CONFLICT)
                .body(new ApiModels.ErrorResponse("DATA_CONFLICT", "数据冲突，请检查名称、记录状态和关联数据。"));
    }

    @ExceptionHandler(HttpMessageNotReadableException.class)
    public ResponseEntity<ApiModels.ErrorResponse> unreadable(HttpMessageNotReadableException ex) {
        return ResponseEntity.badRequest().body(new ApiModels.ErrorResponse("INVALID_BODY", "请求内容或日期格式不正确。"));
    }
}
