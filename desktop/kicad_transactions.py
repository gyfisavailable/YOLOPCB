"""Document-scoped commits for KiCad 10.0.7+ and older official Python bindings.

The bundled kicad-python 0.8 protocol predates ItemHeader on Begin/EndCommit.
Keep the compatibility descriptors private: never patch the installed SDK.
Wire fields follow KiCad's 10.0.8 api/proto/common/commands/editor_commands.proto.
"""
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from kipy.proto.common.commands import editor_commands_pb2 as commands


def _commit_types():
    if 'header' in commands.BeginCommit.DESCRIPTOR.fields_by_name:
        return commands.BeginCommit, commands.EndCommit
    pool = descriptor_pool.DescriptorPool()
    def add_dependencies(file):
        for dependency in file.dependencies:
            add_dependencies(dependency)
        pool.AddSerializedFile(file.serialized_pb)
    for dependency in commands.DESCRIPTOR.dependencies:
        add_dependencies(dependency)
    schema = descriptor_pb2.FileDescriptorProto()
    commands.DESCRIPTOR.CopyToProto(schema)
    for message in schema.message_type:
        if message.name in ('BeginCommit', 'EndCommit'):
            message.field.add(name='header', number=1 if message.name=='BeginCommit' else 4,
                              label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL,
                              type=descriptor_pb2.FieldDescriptorProto.TYPE_MESSAGE,
                              type_name='.kiapi.common.types.ItemHeader')
    pool.Add(schema)
    return tuple(message_factory.GetMessageClass(pool.FindMessageTypeByName('kiapi.common.commands.'+name))
                 for name in ('BeginCommit','EndCommit'))


BeginCommit, EndCommit = _commit_types()


def begin_commit(api, document):
    command = BeginCommit()
    command.header.document.ParseFromString(document.SerializeToString())
    return api._client.send(command, commands.BeginCommitResponse).id


def end_commit(api, document, commit_id, message='', drop=False):
    command = EndCommit()
    command.header.document.ParseFromString(document.SerializeToString())
    command.id.ParseFromString(commit_id.SerializeToString())
    command.action = commands.CMA_DROP if drop else commands.CMA_COMMIT
    command.message = message
    api._client.send(command, commands.EndCommitResponse)
