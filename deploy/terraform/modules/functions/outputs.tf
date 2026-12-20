output "function_names" {
  description = "registrar, retrain, dataset, weekly_report => function name"
  value = {
    registrar     = aws_lambda_function.registrar.function_name
    retrain       = aws_lambda_function.retrain.function_name
    dataset       = aws_lambda_function.dataset.function_name
    weekly_report = aws_lambda_function.weekly_report.function_name
  }
}

output "function_arns" {
  value = {
    registrar     = aws_lambda_function.registrar.arn
    retrain       = aws_lambda_function.retrain.arn
    dataset       = aws_lambda_function.dataset.arn
    weekly_report = aws_lambda_function.weekly_report.arn
  }
}
