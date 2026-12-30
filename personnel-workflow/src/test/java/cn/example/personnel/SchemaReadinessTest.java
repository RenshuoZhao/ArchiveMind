package cn.example.personnel;
import static org.junit.jupiter.api.Assertions.*;
import org.junit.jupiter.api.Test;
import org.springframework.jdbc.BadSqlGrammarException;
class SchemaReadinessTest {
 @Test void missingTableHasActionable503(){
   var response=new ApiExceptionHandler().schema(new BadSqlGrammarException("query","withheld",new java.sql.SQLException("withheld","42S02",1146)));
   assertEquals(503,response.getStatusCode().value());assertEquals("SCHEMA_NOT_READY",response.getBody().code());assertFalse(response.getBody().message().contains("withheld"));
 }
 @Test void unrelatedSqlDefectIsNotClaimedToBeAMigration(){
   var response=new ApiExceptionHandler().schema(new BadSqlGrammarException("query","withheld",new java.sql.SQLException("withheld","42000",1064)));
   assertEquals(500,response.getStatusCode().value());assertEquals("QUERY_FAILED",response.getBody().code());
 }
}
