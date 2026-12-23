// Constrained, on-device inference for the disposable DSH integration check.
import Foundation
import FoundationModels

@main
struct MailModel {
    static func main() async {
        guard SystemLanguageModel.default.isAvailable else {
            FileHandle.standardError.write(Data("On-device model unavailable.\n".utf8))
            exit(2)
        }
        let input = String(decoding: FileHandle.standardInput.readDataToEndOfFile(), as: UTF8.self)
        let session = LanguageModelSession(instructions: """
            You are testing a mailbox. Choose the next action.
            With no tool result, choose inbox. With an inbox result, choose reply
            and copy the message id and receipt code. With a reply result, choose finish.
            Only use the provided mailbox data.
            """)
        var properties: [DynamicGenerationSchema.Property] = [
            .init(name: "action", schema: .init(name: "Action", anyOf: ["inbox", "reply", "finish"]))
        ]
        if input.contains("Inbox result:") {
            properties.append(.init(name: "message_id", description: "Copy the message id.",
                                    schema: .init(type: Int.self)))
            properties.append(.init(name: "text", description: "Copy only the exact receipt code.",
                                    schema: .init(type: String.self)))
        }
        let fields = DynamicGenerationSchema(name: "Decision", properties: properties)
        do {
            let result = try await session.respond(
                to: input,
                schema: GenerationSchema(root: fields, dependencies: []),
                options: GenerationOptions(sampling: .greedy, maximumResponseTokens: 128)
            )
            FileHandle.standardOutput.write(Data(result.content.jsonString.utf8))
        } catch {
            FileHandle.standardError.write(Data("Local inference failed.\n".utf8))
            exit(3)
        }
    }
}
